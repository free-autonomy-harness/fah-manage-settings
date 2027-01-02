"""Тесты merge-train dispatcher'а.

Контракт: train сам ничего не мержит и за прогон делает не больше одного
workflow_dispatch manual-dev-merge на КАЖДУЮ свободную lane (per-repository
полосу merger'а), а не один глобально. Dispatch разрешён только для enabled
канала с открытым non-draft PR на exact head SHA, полным Files API ==
allowed_paths, успешными native checks, отсутствием cached reject (unavailable
ограничен), свободной lane канала и без уже смерженного/проваленного
dispatch'а на этом SHA.
Merger всегда диспатчится с ref=main: self-канал передаёт ветку policy-PR
только input'ом policy_ref (policy как данные), обычный канал -- policy_ref=main.
Event-режим workflow_run по умолчанию apply и не дублирует только что
обработанный SHA; workflow_dispatch по умолчанию dry-run.
"""
from __future__ import annotations

import base64
import io
import json
import os
import sys
import tempfile
import types
import unittest
import urllib.error
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import manual_dev_merge as mdm  # noqa: E402
import merge_train as mt  # noqa: E402
from fah_config import canonical_repo  # noqa: E402
from gh import GitHubError  # noqa: E402


def core_repo() -> str:
    return canonical_repo("core")

HEAD_SHA = "a" * 40
OTHER_SHA = "b" * 40
BASE_SHA = "c" * 40
REVIEWER_APP_ID = 424242
MANAGE_APP_ID = 130773
NATIVE_APP_ID = 15368
MANAGE_REPO = "free-autonomy-harness/fah-manage-settings"
WORKFLOW = ROOT / ".github" / "workflows" / "merge-train.yml"
MERGER_WORKFLOW = ROOT / ".github" / "workflows" / "manual-dev-merge.yml"


# -------------------------------------------------------------------- fakes
class FakeGitHub:
    """Минимальный REST-двойник: prefix routes, POST log, artifact download."""

    def __init__(self) -> None:
        self._gets: list[tuple[str, object]] = []
        self.gets: list[str] = []
        self.posts: list[tuple[str, object]] = []
        self.downloads: dict[str, bytes] = {}
        self.post_hook = None
        # Review-fix ledger-комментарии PR: без явного маршрута -- пусто
        # (прогонов review-fix нет, гейт не блокирует).
        self.issue_comments: list[dict] = []

    def on_get(self, prefix: str, payload: object) -> "FakeGitHub":
        # Повторная настройка того же prefix'а заменяет прежний ответ.
        self._gets = [
            (known, value) for known, value in self._gets if known != prefix
        ]
        self._gets.append((prefix, payload))
        return self

    def get(self, path: str):
        self.gets.append(path)
        if path.endswith("/comments"):
            return list(self.issue_comments)
        for prefix, payload in self._gets:
            if path.startswith(prefix):
                return payload(path) if callable(payload) else payload
        raise GitHubError(404, f"no fake route for {path}", path)

    def post(self, path: str, data=None):
        self.posts.append((path, data))
        if self.post_hook is not None:
            self.post_hook()
        return None

    def download(self, url: str) -> bytes:
        if url not in self.downloads:
            raise RuntimeError(f"no fake artifact for {url}")
        return self.downloads[url]


def channel(
    channel_id: str = "test-channel",
    *,
    repository: str = "free-autonomy-harness/fah-shell",
    pr: int = 1,
    head_ref: str = "manual/test-channel",
    base_ref: str = "main",
    native_checks: tuple[str, ...] = ("unit",),
    allowed_paths: tuple[str, ...] | None = None,
    enabled: bool = True,
) -> mdm.ChannelPolicy:
    return mdm.ChannelPolicy(
        channel_id=channel_id,
        enabled=enabled,
        repository=repository,
        base_ref=base_ref,
        head_ref=head_ref,
        pr=pr,
        native_checks=native_checks,
        issue=None,
        issue_repo=None,
        allowed_paths=allowed_paths,
    )


def channel_payload(policy: mdm.ChannelPolicy) -> dict:
    return {
        "enabled": policy.enabled,
        "repository": policy.repository,
        "base_ref": policy.base_ref,
        "head_ref": policy.head_ref,
        "pr": policy.pr,
        "native_checks": list(policy.native_checks),
        "issue": None,
        "issue_repo": None,
        "allowed_paths": (
            None if policy.allowed_paths is None else list(policy.allowed_paths)
        ),
    }


def pr_payload(
    policy: mdm.ChannelPolicy,
    *,
    sha: str = HEAD_SHA,
    state: str = "open",
    draft: bool = False,
    merged: bool = False,
    mergeable: bool = True,
    mergeable_state: str = "clean",
    changed_files: int = 1,
    labels: list[dict] | None = None,
) -> dict:
    return {
        "labels": list(labels or []),
        "number": policy.pr,
        "state": state,
        "draft": draft,
        "merged": merged,
        "merged_at": None,
        "mergeable": mergeable,
        "mergeable_state": mergeable_state,
        "base": {
            "ref": policy.base_ref,
            "sha": BASE_SHA,
            "repo": {"full_name": policy.repository},
        },
        "head": {
            "ref": policy.head_ref,
            "sha": sha,
            "repo": {"full_name": policy.repository},
        },
        "title": "Test PR",
        "body": "Test body",
        "changed_files": changed_files,
    }


def file_entry(name: str, status: str = "modified") -> dict:
    return {
        "filename": name,
        "status": status,
        "patch": "@@ -1 +1 @@\n-old\n+new\n",
    }


def native_run(
    name: str = "unit",
    *,
    sha: str = HEAD_SHA,
    conclusion: str = "success",
    status: str = "completed",
    app_id: int = NATIVE_APP_ID,
    run_id: int = 10,
) -> dict:
    return {
        "id": run_id,
        "name": name,
        "head_sha": sha,
        "status": status,
        "conclusion": conclusion,
        "app": {"id": app_id},
        "details_url": "https://github.com/free-autonomy-harness/fah-shell/actions/runs/10",
    }


def review_run(
    *,
    run_id: int = 100,
    sha: str = HEAD_SHA,
    status: str = "completed",
    conclusion: str = "failure",
    title: str = "meta-review: rejected",
    summary: str = "Verdict: `reject`",
    app_id: int = REVIEWER_APP_ID,
) -> dict:
    return {
        "id": run_id,
        "name": "meta-review",
        "head_sha": sha,
        "status": status,
        "conclusion": conclusion,
        "app": {"id": app_id},
        "output": {"title": title, "summary": summary},
        "details_url": (
            "https://github.com/free-autonomy-harness/fah-verify/actions/runs/1"
        ),
    }


def unavailable_run(run_id: int = 101, sha: str = HEAD_SHA) -> dict:
    return review_run(
        run_id=run_id,
        sha=sha,
        title="meta-review: reviewer unavailable",
        summary="Verdict: `unavailable`",
    )


def success_run(run_id: int = 102, sha: str = HEAD_SHA) -> dict:
    return review_run(
        run_id=run_id,
        sha=sha,
        conclusion="success",
        title="meta-review: approved",
        summary="Verdict: `approve`",
    )


def check_runs_handler(runs_by_name: dict[str, list[dict]]):
    def handler(path: str) -> dict:
        query = parse_qs(urlparse(path).query)
        name = (query.get("check_name") or [""])[0]
        return {"check_runs": runs_by_name.get(name, [])}

    return handler


def runs_pages_handler(
    pages: dict[int, list[dict]], *, total_count: int | None = None
):
    """Постраничный ответ runs API: страница из query ``page``."""

    def handler(path: str) -> dict:
        query = parse_qs(urlparse(path).query)
        page = int((query.get("page") or ["1"])[0])
        status = (query.get("status") or [None])[0]
        if status:
            flat = [run for runs in pages.values() for run in runs]
            filtered = [r for r in flat if r.get("status") == status]
            payload: dict = {
                "workflow_runs": filtered if page == 1 else [],
                "total_count": len(filtered),
            }
            return payload
        payload = {"workflow_runs": pages.get(page, [])}
        if total_count is not None:
            payload["total_count"] = total_count
        return payload

    return handler


def completed_runs(start: int, count: int) -> list[dict]:
    return [
        {"id": start + index, "status": "completed", "conclusion": "success"}
        for index in range(count)
    ]


def reversed_rank(calls: list | None = None):
    """Fake rank_ready: обратный порядок + audit E (channel -> позиция)."""

    def fake(state, candidate_ids, expected_out=None):
        ids = list(candidate_ids)
        if calls is not None:
            calls.append((state, ids))
        order = list(reversed(ids))
        if expected_out is not None:
            expected_out.update(
                {channel_id: float(index) for index, channel_id in enumerate(order)}
            )
        return order

    return fake


def artifact_zip(result: dict) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "manual-dev-merge-result.json", json.dumps(result)
        )
    return buffer.getvalue()


def policy_document(*policies: mdm.ChannelPolicy) -> dict:
    return {
        "version": 1,
        "owner": "free-autonomy-harness",
        "channels": {
            policy.channel_id: channel_payload(policy) for policy in policies
        },
    }


def contents_payload(document: dict) -> dict:
    return {
        "type": "file",
        "encoding": "base64",
        "content": base64.b64encode(
            yaml.safe_dump(document, sort_keys=False).encode("utf-8")
        ).decode("ascii"),
    }


class MergeTrainTestCase(unittest.TestCase):
    def setUp(self) -> None:
        # Три клиента как в workflow: reader = GITHUB_TOKEN (все обычные
        # GET'ы), app = App-токен (единственный POST dispatch'ей),
        # protector = read-only App-токен (administration: read, только
        # branch protection).
        self.reader = FakeGitHub()
        self.app = FakeGitHub()
        self.protector = FakeGitHub()
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/actions/workflows/{mt.MERGER_WORKFLOW_FILE}/runs",
            {"workflow_runs": []},
        )
        self._temp_files: list[str] = []
        # Детерминизм: ambient env GitHub Actions не должен менять режим
        # запуска или упираться в dispatch-ref guard, а лимит полосы не
        # должен протекать из окружения разработчика/CI в чужие тесты.
        # Конкретные тесты переопределяют переменные через patch.dict сами.
        patcher = mock.patch.dict(
            os.environ,
            {
                "GITHUB_EVENT_NAME": "",
                "GITHUB_REF": "refs/heads/main",
                mt.LANE_CONCURRENCY_ENV: "",
                mt.UNAVAILABLE_RETRIES_ENV: "",
                mt.MERGER_ATTEMPTS_ENV: "",
                mt.PRE_REVIEW_RETRIES_ENV: "",
                mt.MERGE_FAILURE_RETRIES_ENV: "",
                mt.NATIVE_RERUNS_ENV: "",
                mt.NATIVE_RETRYABLE_CONCLUSIONS_ENV: "",
                mt.PRODUCER_ATTEMPTS_ENV: "",
                mt.PRODUCER_ATTEMPTS_COOLDOWN_ENV: "",
                mt.PRODUCER_PENDING_TTL_ENV: "",
                mt.PRODUCER_DISPATCH_LIMIT_ENV: "",
                mt.RETRY_BACKOFF_ENV: "",
                mt.TRAIN_WAIT_AFTER_DISPATCH_ENV: "",
                # Self-retry по умолчанию выключен: тесты одного цикла не
                # должны ждать/повторять. Retry-тесты включают его сами.
                mt.RETRY_BUDGET_ENV: "0",
                mt.RETRY_INTERVAL_ENV: "",
                mt.CYCLE_BUDGET_ENV: "",
                # Авто-каналы -- опциональная ёмкость: ambient env не должен
                # незаметно включать scan/API-вызовы в чужих тестах.
                mt.AUTO_CHANNELS_ENV: "",
                mt.POLICY_PR_BOOTSTRAP_ENV: "",
                mdm.PR_UNCONFIRMED_LABEL_ENV: "",
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        # Snap-классификация producer-сбоя не ходит в сеть из тестов: путь
        # подменяется здесь, а тесты Snap-контракта ставят decide_fn явно.
        # Иначе ambient SUBQ_API_KEY в окружении разработчика сделал бы
        # прогон зависимым от сети.
        snap_patcher = mock.patch.object(mt, "_default_decide", return_value=None)
        snap_patcher.start()
        self.addCleanup(snap_patcher.stop)

    def tearDown(self) -> None:
        # Инвариант токенов после КАЖДОГО теста (включая негативные):
        # read-клиент (GITHUB_TOKEN) никогда не POST'ит; App-клиент не GET'ит
        # ничего, кроме actions/variables (единственный эндпоинт, который
        # GITHUB_TOKEN не может читать в чужом репо); protection-клиент
        # читает ТОЛЬКО branch protection и никогда не POST'ит. Иначе
        # смешение ролей токенов осталось бы незамеченным.
        self.assertEqual(self.reader.posts, [])
        self.assertEqual(
            [path for path in self.app.gets if "/actions/variables/" not in path],
            [],
        )
        self.assertEqual(self.protector.posts, [])
        self.assertEqual(
            [path for path in self.protector.gets if "/protection/" not in path],
            [],
        )
        for path in self._temp_files:
            try:
                os.unlink(path)
            except OSError:
                pass

    def write_manifest(self, *policies: mdm.ChannelPolicy) -> str:
        fd, path = tempfile.mkstemp(suffix=".yml")
        os.close(fd)
        self._temp_files.append(path)
        Path(path).write_text(
            yaml.safe_dump(
                {
                    "version": 1,
                    "owner": "free-autonomy-harness",
                    "channels": {
                        policy.channel_id: channel_payload(policy)
                        for policy in policies
                    },
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        return path

    def write_event(self, payload: dict) -> str:
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        self._temp_files.append(path)
        Path(path).write_text(json.dumps(payload), encoding="utf-8")
        return path

    def setup_channel(
        self,
        policy: mdm.ChannelPolicy,
        *,
        sha: str = HEAD_SHA,
        file_names: list[str] | None = None,
        native_runs: list[dict] | None = None,
        review_runs: list[dict] | None = None,
        state: str = "open",
        draft: bool = False,
        merged: bool = False,
        mergeable: bool = True,
        mergeable_state: str = "clean",
        labels: list[dict] | None = None,
    ) -> None:
        repo = policy.repository
        if file_names is None:
            file_names = (
                list(policy.allowed_paths)
                if policy.allowed_paths is not None
                else ["src/app.py"]
            )
        entries = [file_entry(name) for name in file_names]
        self.reader.on_get(
            f"/repos/{repo}/pulls/{policy.pr}/files", entries
        )
        self.reader.on_get(
            f"/repos/{repo}/pulls/{policy.pr}",
            pr_payload(
                policy,
                sha=sha,
                state=state,
                draft=draft,
                merged=merged,
                mergeable=mergeable,
                mergeable_state=mergeable_state,
                changed_files=len(entries),
                labels=labels,
            ),
        )
        runs_by_name: dict[str, list[dict]] = {}
        for name in policy.native_checks:
            runs_by_name[name] = (
                native_runs
                if native_runs is not None
                else [native_run(name=name, sha=sha)]
            )
        runs_by_name["meta-review"] = review_runs or []
        self.reader.on_get(
            f"/repos/{repo}/commits/{sha}/check-runs",
            check_runs_handler(runs_by_name),
        )
        self.reader.on_get(
            f"/repos/{repo}/actions/variables/HARNESS_PAUSED", {"value": "false"}
        )

    def add_run(
        self,
        run_id: int,
        sha: str,
        *,
        conclusion: str = "failure",
        merged: bool = False,
        status: str = "completed",
        meta_review_dispatched: bool = True,
        review_run_id: int = 0,
        review_unavailable_run_id: int = 0,
        review_class: str = "",
        error_class: str = "",
        forward_error_class: str = "",
        channel_id: str = "",
        pr: int = 0,
    ) -> None:
        artifact_url = (
            f"https://api.github.com/repos/{MANAGE_REPO}/actions/artifacts/{run_id}/zip"
        )
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/actions/runs/{run_id}/artifacts",
            {
                "artifacts": [
                    {
                        "name": mt.RESULT_ARTIFACT,
                        "expired": False,
                        "archive_download_url": artifact_url,
                    }
                ]
            },
        )
        result = {
            "expected_head_sha": sha,
            "merged": merged,
            "meta_review_dispatched": meta_review_dispatched,
        }
        if review_run_id:
            result["review_run_id"] = review_run_id
        if review_unavailable_run_id:
            result["review_unavailable_run_id"] = review_unavailable_run_id
        if review_class:
            result["review_class"] = review_class
        if error_class:
            result["merge_failure_signal"] = {"error_class": error_class}
        if forward_error_class:
            # Так merger помечает сбой доставки review-fix/merge-failure.
            result["forward_error"] = {
                "error_class": forward_error_class,
                "events": ["review-fix"],
            }
            result["error_class"] = forward_error_class
        if channel_id:
            result["channel_id"] = channel_id
        if pr:
            result["pr"] = pr
        self.reader.downloads[artifact_url] = artifact_zip(result)
        runs = self._runs_payload()
        runs.append(
            {
                "id": run_id,
                "status": status,
                "conclusion": conclusion,
                "event": "workflow_dispatch",
            }
        )
        self.set_runs(runs)

    def _runs_payload(self) -> list[dict]:
        for prefix, payload in self.reader._gets:
            if prefix.endswith(f"/{mt.MERGER_WORKFLOW_FILE}/runs"):
                if callable(payload):
                    return list(payload(prefix).get("workflow_runs") or [])
                return list(payload.get("workflow_runs") or [])
        return []

    def set_runs(self, runs: list[dict]) -> None:
        self.reader._gets = [
            (prefix, payload)
            for prefix, payload in self.reader._gets
            if not prefix.endswith(f"/{mt.MERGER_WORKFLOW_FILE}/runs")
        ]
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/actions/workflows/{mt.MERGER_WORKFLOW_FILE}/runs",
            {"workflow_runs": runs},
        )

    def base_argv(self, manifest: str) -> list[str]:
        return [
            "--manifest",
            manifest,
            "--pause-value",
            "false",
            "--reviewer-app-id",
            str(REVIEWER_APP_ID),
            "--manage-app-id",
            str(MANAGE_APP_ID),
            "--merger-operator",
            "harness-bot[bot]",
            "--dispatch-actor",
            "harness-bot[bot]",
        ]

    def run_cli(
        self,
        argv: list[str],
        *,
        protection: bool = True,
        clock=None,
        sleep=None,
    ) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        kwargs = {"sleep": sleep if sleep is not None else (lambda _seconds: None)}
        if clock is not None:
            kwargs["clock"] = clock
        if protection:
            kwargs["protection_gh"] = self.protector
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = mt.main(
                argv,
                gh=self.app,
                gh_read=self.reader,
                **kwargs,
            )
        return code, stdout.getvalue(), stderr.getvalue()

    def evaluate(
        self,
        policy: mdm.ChannelPolicy,
        *,
        pause_value: str = "false",
        exclude: str = "",
        runs: list[dict] | None = None,
        max_unavailable_retries: int | None = None,
        retry: mt.RetryPolicy | None = None,
    ) -> mt.Decision:
        history = mt.RunHistory(
            self.reader, MANAGE_REPO, runs or [], limit=len(runs or [])
        )
        return mt.evaluate_channel(
            self.reader,
            policy,
            reviewer_app_id=REVIEWER_APP_ID,
            manage_app_id=MANAGE_APP_ID,
            pause_value=pause_value,
            history=history,
            retry=retry,
            max_unavailable_retries=max_unavailable_retries,
            exclude_head_sha=exclude,
        )


# --------------------------------------------------------------- happy path
class DispatchTest(MergeTrainTestCase):
    def test_ready_channel_dispatches_exactly_once(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        manifest = self.write_manifest(policy)
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 1)
        # Клиенты не смешиваются: POST -- только App, GET -- только reader
        # (исключение -- actions/variables, см. tearDown).
        self.assertEqual(
            [path for path in self.app.gets if "/actions/variables/" not in path],
            [],
        )
        self.assertEqual(self.reader.posts, [])
        self.assertTrue(self.reader.gets)
        path, data = self.app.posts[0]
        self.assertEqual(
            path,
            f"/repos/{MANAGE_REPO}/actions/workflows/"
            f"{mt.MERGER_WORKFLOW_FILE}/dispatches",
        )
        self.assertEqual(data["ref"], "main")
        self.assertEqual(
            data["inputs"],
            {
                "channel_id": policy.channel_id,
                "expected_head_sha": HEAD_SHA,
                "lane": policy.repository,
                # Обычный канал: policy читается только из main.
                "policy_ref": "main",
            },
        )
        plan = json.loads(stdout)
        self.assertEqual(plan["mode"], "apply")
        self.assertEqual(plan["ready"], [policy.channel_id])

    def test_unreadable_repo_skips_channel_and_train_continues(self) -> None:
        # GITHUB_TOKEN привязан к repository этого job'а: чужой repository
        # может ответить 404/403. Train обязан пропустить канал с явной
        # причиной и продолжить, а не упасть целиком (FakeGitHub даёт 404
        # на неизвестный маршрут -- как живой API для недоступного репо).
        foreign = channel(
            "foreign", repository="free-autonomy-harness/fah-docs", pr=9
        )
        readable = channel("readable")
        self.setup_channel(readable)
        manifest = self.write_manifest(foreign, readable)
        code, stdout, stderr = self.run_cli(self.base_argv(manifest) + ["--apply"])
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        decisions = {d["channel_id"]: d for d in plan["decisions"]}
        self.assertEqual(decisions["foreign"]["action"], "skip")
        self.assertIn("PR недоступен", decisions["foreign"]["reason"])
        self.assertEqual(plan["ready"], [readable.channel_id])
        self.assertEqual(len(self.app.posts), 1)
        self.assertEqual(self.reader.posts, [])

    def test_target_pause_variable_reads_fall_back_to_app(self) -> None:
        # GITHUB_TOKEN ограничен текущим репо: HARNESS_PAUSED чужого репо
        # отвечает 403. Train читает его App-токеном (actions permission),
        # иначе все чужие каналы вечно skip'ались бы.
        policy = channel()
        self.setup_channel(policy)
        self.reader.on_get(
            f"/repos/{policy.repository}/actions/variables/HARNESS_PAUSED",
            lambda _path: (_ for _ in ()).throw(mt.GitHubError(403, "Forbidden")),
        )
        self.app.on_get(
            f"/repos/{policy.repository}/actions/variables/HARNESS_PAUSED",
            {"value": "false"},
        )
        manifest = self.write_manifest(policy)
        code, stdout, stderr = self.run_cli(self.base_argv(manifest) + ["--apply"])
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 1)
        self.assertEqual(
            self.app.gets,
            [f"/repos/{policy.repository}/actions/variables/HARNESS_PAUSED"],
        )
        self.assertEqual(self.reader.posts, [])

    def test_unreadable_pause_does_not_block_dispatch(self) -> None:
        # Target HARNESS_PAUSED не читается ни одним токеном train'а (403):
        # dispatch разрешён, merger сам проверит pause fail-closed.
        policy = channel()
        self.setup_channel(policy)
        self.reader.on_get(
            f"/repos/{policy.repository}/actions/variables/HARNESS_PAUSED",
            lambda _path: (_ for _ in ()).throw(mt.GitHubError(403, "Forbidden")),
        )
        self.app.on_get(
            f"/repos/{policy.repository}/actions/variables/HARNESS_PAUSED",
            lambda _path: (_ for _ in ()).throw(mt.GitHubError(403, "Forbidden")),
        )
        manifest = self.write_manifest(policy)
        code, stdout, stderr = self.run_cli(self.base_argv(manifest) + ["--apply"])
        self.assertEqual(code, 0, stderr)
        self.assertIn("target pause неизвестен", stderr)
        self.assertEqual(len(self.app.posts), 1)
        plan = json.loads(stdout)
        self.assertEqual(plan["ready"], [policy.channel_id])

    def test_non_http_pause_error_still_blocks(self) -> None:
        # Только 403/404 advisory: сетевые/5xx ошибки чтения pause остаются
        # фатальными (fail-closed), dispatch не происходит.
        policy = channel()
        self.setup_channel(policy)
        self.reader.on_get(
            f"/repos/{policy.repository}/actions/variables/HARNESS_PAUSED",
            lambda _path: (_ for _ in ()).throw(mt.GitHubError(500, "Server Error")),
        )
        manifest = self.write_manifest(policy)
        code, stdout, stderr = self.run_cli(self.base_argv(manifest) + ["--apply"])
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertEqual(plan["ready"], [])
        decisions = {d["channel_id"]: d for d in plan["decisions"]}
        self.assertEqual(decisions[policy.channel_id]["action"], "skip")

    def test_dispatch_merger_refuses_empty_lane(self) -> None:
        decision = mt.Decision(
            channel_id="broken",
            action="dispatch_merger",
            reason="test",
            repository="",
            head_sha=HEAD_SHA,
            dispatch_ref="main",
        )
        result = mt.dispatch_merger(self.app, self.reader, MANAGE_REPO, decision)
        self.assertFalse(result["dispatched"])
        self.assertIn("lane", result["reason"])
        self.assertEqual(self.app.posts, [])

    def test_dry_run_is_default_and_never_dispatches(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        manifest = self.write_manifest(policy)
        code, stdout, stderr = self.run_cli(self.base_argv(manifest))
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertEqual(plan["mode"], "dry_run")
        self.assertEqual(plan["ready"], [policy.channel_id])

    def test_explicit_dry_run_wins_even_in_apply_default_event(self) -> None:
        self.assertEqual(
            mt.resolve_mode(event_name="workflow_run", dry_run=True, apply=False),
            "dry_run",
        )
        self.assertEqual(
            mt.resolve_mode(event_name="workflow_dispatch", dry_run=False, apply=False),
            "dry_run",
        )
        self.assertEqual(
            mt.resolve_mode(event_name="workflow_run", dry_run=False, apply=False),
            "apply",
        )
        with self.assertRaises(mt.MergeTrainError):
            mt.resolve_mode(event_name="schedule", dry_run=True, apply=True)

    def test_merger_always_runs_from_main_and_only_policy_ref_differs(self) -> None:
        ordinary = channel()
        self.assertEqual(mt.dispatch_ref(ordinary), "main")
        self.assertEqual(mt.merger_policy_ref(ordinary), "main")
        self_channel = channel(
            "manage-self",
            repository=MANAGE_REPO,
            pr=7,
            head_ref="feat/policy-wave",
            allowed_paths=("manual-dev-channels.yml",),
        )
        # Workflow/скрипт -- всегда main; ветка -- только данные policy_ref.
        self.assertEqual(mt.dispatch_ref(self_channel), "main")
        self.assertEqual(mt.merger_policy_ref(self_channel), "feat/policy-wave")

    def test_self_channel_dispatches_from_main(self) -> None:
        policy = channel(
            "manage-self",
            repository=MANAGE_REPO,
            pr=7,
            head_ref="feat/policy-wave",
            allowed_paths=("manual-dev-channels.yml",),
        )
        self.assertTrue(mt.is_self_channel(policy))
        self.setup_channel(
            policy, file_names=["manual-dev-channels.yml"]
        )
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml",
            contents_payload(policy_document(policy)),
        )
        manifest = self.write_manifest(policy)
        code, _, stderr = self.run_cli(self.base_argv(manifest) + ["--apply"])
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 1)
        # Merger никогда не диспатчится с ветки PR: workflow исполнялся бы из
        # ветки с секретами и App-токеном.
        self.assertEqual(self.app.posts[0][1]["ref"], "main")
        # Ветка -- только policy_ref (данные), workflow/скрипт -- из main.
        self.assertEqual(
            self.app.posts[0][1]["inputs"]["policy_ref"], "feat/policy-wave"
        )
        # Полоса = repository канала, а не head_ref.
        self.assertEqual(self.app.posts[0][1]["inputs"]["lane"], MANAGE_REPO)
        # Policy ветки читается на exact head SHA, main -- для existence check.
        contents_gets = [
            path
            for path in self.reader.gets
            if "/contents/manual-dev-channels.yml" in path
        ]
        self.assertTrue(contents_gets)
        self.assertIn(f"ref={HEAD_SHA}", contents_gets[0])
        self.assertIn("ref=main", contents_gets[-1])

    def test_new_self_channel_dispatches_with_policy_ref(self) -> None:
        # Канал есть только в ветке PR: merger читает ветку как policy_ref и
        # сам проверяет строгую форму новой записи, поэтому train диспатчит
        # его с ref=main, а не ждёт ручного вмешательства.
        policy = channel(
            "manage-self",
            repository=MANAGE_REPO,
            pr=7,
            head_ref="feat/policy-wave",
            allowed_paths=("manual-dev-channels.yml",),
        )
        self.setup_channel(policy, file_names=["manual-dev-channels.yml"])

        def contents(path: str) -> dict:
            if "ref=main" in path:
                return contents_payload(policy_document())
            return contents_payload(policy_document(policy))

        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml", contents
        )
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(self.base_argv(manifest) + ["--apply"])
        self.assertEqual(code, 0)
        self.assertEqual(len(self.app.posts), 1)
        self.assertEqual(self.app.posts[0][1]["ref"], "main")
        self.assertEqual(
            self.app.posts[0][1]["inputs"]["policy_ref"], "feat/policy-wave"
        )
        plan = json.loads(stdout)
        self.assertEqual(plan["ready"], [policy.channel_id])

    def test_head_sha_change_before_dispatch_cancels_post(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        calls = {"n": 0}

        def pr_payload_handler(_path: str) -> dict:
            calls["n"] += 1
            sha = HEAD_SHA if calls["n"] == 1 else OTHER_SHA
            return pr_payload(policy, sha=sha)

        self.reader.on_get(
            f"/repos/{policy.repository}/pulls/{policy.pr}", pr_payload_handler
        )
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(self.base_argv(manifest) + ["--apply"])
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertIn("TOCTOU", plan["reason"])
        self.assertFalse(plan["dispatched"][0]["dispatched"])

    def test_self_channel_policy_drift_cancels_post(self) -> None:
        # Локальный manifest -- main на момент checkout (уже widened), ветка PR
        # совпадает с ним, а live main уехал на обычную запись. Guard обязан
        # сверяться именно с live main: под устаревшим локальным main dispatch
        # прошёл бы, хотя merger из main увидит другую policy.
        policy = channel(
            "manage-self",
            repository=MANAGE_REPO,
            pr=7,
            head_ref="feat/policy-wave",
            allowed_paths=(
                "manual-dev-channels.yml",
                "scripts/manual_dev_merge.py",
            ),
        )
        self.setup_channel(
            policy,
            file_names=["manual-dev-channels.yml", "scripts/manual_dev_merge.py"],
        )
        ordinary = channel(
            "manage-self",
            repository=MANAGE_REPO,
            pr=7,
            head_ref="feat/policy-wave",
            allowed_paths=("manual-dev-channels.yml",),
        )

        def contents(path: str) -> dict:
            if f"ref={HEAD_SHA}" in path:
                return contents_payload(policy_document(policy))
            self.assertIn("ref=main", path)
            return contents_payload(policy_document(ordinary))

        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml", contents
        )
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(self.base_argv(manifest) + ["--apply"])
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertIn("policy drift", plan["reason"])
        self.assertIn("allowed_paths", plan["reason"])
        # В reason -- значения live main, а не локального manifest.
        self.assertIn("main=('manual-dev-channels.yml',)", plan["reason"])
        self.assertIn(
            "branch=('manual-dev-channels.yml', 'scripts/manual_dev_merge.py')",
            plan["reason"],
        )

    def test_self_channel_stale_document_cancels_post(self) -> None:
        # Своя запись в ветке идентична main, но канал main-only был уже на
        # merge-base ветки и ветка его удалила. Merger отклонит policy_ref,
        # поэтому train не диспатчит заведомо красный run.
        policy = channel(
            "manage-self",
            repository=MANAGE_REPO,
            pr=7,
            head_ref="feat/policy-wave",
            allowed_paths=("manual-dev-channels.yml",),
        )
        self.setup_channel(policy, file_names=["manual-dev-channels.yml"])
        newer = channel("main-only", pr=11, head_ref="manual/main-only")

        def contents(path: str) -> dict:
            if f"ref={HEAD_SHA}" in path:
                return contents_payload(policy_document(policy))
            if f"ref={BASE_SHA}" in path:
                return contents_payload(policy_document(policy, newer))
            self.assertIn("ref=main", path)
            return contents_payload(policy_document(policy, newer))

        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml", contents
        )
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/compare/main...{HEAD_SHA}",
            {"merge_base_commit": {"sha": BASE_SHA}},
        )
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(self.base_argv(manifest) + ["--apply"])
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertIn("устаревший снимок main", plan["reason"])
        self.assertIn("main-only", plan["reason"])
        self.assertIn("отсутствует в policy ветки", plan["reason"])

    def test_self_channel_older_base_missing_new_main_channel_dispatches(
        self,
    ) -> None:
        # main-only добавлен в main ПОСЛЕ ответвления ветки (на merge-base его
        # нет): ветка его не трогала, merger пропустит -- train диспатчит.
        policy = channel(
            "manage-self",
            repository=MANAGE_REPO,
            pr=7,
            head_ref="feat/policy-wave",
            allowed_paths=("manual-dev-channels.yml",),
        )
        self.setup_channel(policy, file_names=["manual-dev-channels.yml"])
        newer = channel("main-only", pr=11, head_ref="manual/main-only")

        def contents(path: str) -> dict:
            if f"ref={HEAD_SHA}" in path:
                return contents_payload(policy_document(policy))
            if f"ref={BASE_SHA}" in path:
                return contents_payload(policy_document(policy))
            self.assertIn("ref=main", path)
            return contents_payload(policy_document(policy, newer))

        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml", contents
        )
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/compare/main...{HEAD_SHA}",
            {"merge_base_commit": {"sha": BASE_SHA}},
        )
        manifest = self.write_manifest(policy)
        code, _stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 1)
        self.assertEqual(self.app.posts[0][1]["inputs"]["policy_ref"], policy.head_ref)

    def test_self_channel_equal_documents_make_no_compare_calls(self) -> None:
        policy = channel(
            "manage-self",
            repository=MANAGE_REPO,
            pr=7,
            head_ref="feat/policy-wave",
            allowed_paths=("manual-dev-channels.yml",),
        )
        self.setup_channel(policy, file_names=["manual-dev-channels.yml"])
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml",
            contents_payload(policy_document(policy)),
        )
        manifest = self.write_manifest(policy)
        code, _stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 1)
        self.assertFalse(
            [path for path in self.reader.gets if "/compare/" in path]
        )

    def test_self_channel_compare_garbage_cancels_fail_closed(self) -> None:
        # Compare API вернул мусор без merge_base_commit: merge-base не
        # проверить -> missing-канал = расхождение (fail-closed), без
        # исключения наружу и без dispatch.
        policy = channel(
            "manage-self",
            repository=MANAGE_REPO,
            pr=7,
            head_ref="feat/policy-wave",
            allowed_paths=("manual-dev-channels.yml",),
        )
        self.setup_channel(policy, file_names=["manual-dev-channels.yml"])
        newer = channel("main-only", pr=11, head_ref="manual/main-only")

        def contents(path: str) -> dict:
            if f"ref={HEAD_SHA}" in path:
                return contents_payload(policy_document(policy))
            self.assertIn("ref=main", path)
            return contents_payload(policy_document(policy, newer))

        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml", contents
        )
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/compare/main...{HEAD_SHA}",
            {"unexpected": True},
        )
        manifest = self.write_manifest(policy)
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertIn("устаревший снимок main", plan["reason"])
        self.assertIn("main-only", plan["reason"])
        self.assertIn("merge-base", plan["reason"])

    def test_self_channel_compare_error_cancels_fail_closed(self) -> None:
        policy = channel(
            "manage-self",
            repository=MANAGE_REPO,
            pr=7,
            head_ref="feat/policy-wave",
            allowed_paths=("manual-dev-channels.yml",),
        )
        self.setup_channel(policy, file_names=["manual-dev-channels.yml"])
        newer = channel("main-only", pr=11, head_ref="manual/main-only")

        def contents(path: str) -> dict:
            if f"ref={HEAD_SHA}" in path:
                return contents_payload(policy_document(policy))
            self.assertIn("ref=main", path)
            return contents_payload(policy_document(policy, newer))

        def compare_error(_path: str):
            raise GitHubError(404, "Not Found", "compare")

        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml", contents
        )
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/compare/main...{HEAD_SHA}", compare_error
        )
        manifest = self.write_manifest(policy)
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertIn("устаревший снимок main", plan["reason"])
        self.assertIn("main-only", plan["reason"])
        self.assertIn("merge-base", plan["reason"])

    def test_self_channel_changed_main_field_still_diverges(self) -> None:
        # Канал есть в обоих документах, но поле изменено -> расхождение
        # независимо от merge-base (compare не вызывается).
        policy = channel(
            "manage-self",
            repository=MANAGE_REPO,
            pr=7,
            head_ref="feat/policy-wave",
            allowed_paths=("manual-dev-channels.yml",),
        )
        self.setup_channel(policy, file_names=["manual-dev-channels.yml"])
        other = channel("other", pr=11, head_ref="manual/other")
        changed = channel("other", pr=11, head_ref="manual/renamed")

        def contents(path: str) -> dict:
            if f"ref={HEAD_SHA}" in path:
                return contents_payload(policy_document(policy, other))
            self.assertIn("ref=main", path)
            return contents_payload(policy_document(policy, changed))

        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml", contents
        )
        manifest = self.write_manifest(policy)
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertIn("устаревший снимок main", plan["reason"])
        self.assertIn("other", plan["reason"])
        self.assertIn("head_ref", plan["reason"])
        self.assertFalse(
            [path for path in self.reader.gets if "/compare/" in path]
        )

    def test_self_channel_disable_transition_checks_live_pr(self) -> None:
        # enabled: true→false merger прощает только мёртвому live PR. Train
        # повторяет ту же live-проверку: для живого PR dispatch не делается,
        # для закрытого -- делается.
        policy = channel(
            "manage-self",
            repository=MANAGE_REPO,
            pr=7,
            head_ref="feat/policy-wave",
            allowed_paths=("manual-dev-channels.yml",),
        )
        self.setup_channel(policy, file_names=["manual-dev-channels.yml"])
        other = channel("other", pr=11, head_ref="manual/other")
        disabled_other = channel(
            "other", pr=11, head_ref="manual/other", enabled=False
        )

        def contents(path: str) -> dict:
            if f"ref={HEAD_SHA}" in path:
                return contents_payload(policy_document(policy, disabled_other))
            self.assertIn("ref=main", path)
            return contents_payload(policy_document(policy, other))

        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml", contents
        )
        manifest = self.write_manifest(policy)

        self.reader.on_get(
            f"/repos/{other.repository}/pulls/{other.pr}", {"state": "open"}
        )
        code, stdout, _ = self.run_cli(self.base_argv(manifest) + ["--apply"])
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertIn("other", plan["reason"])
        self.assertIn("ещё открыт", plan["reason"])

        self.reader.on_get(
            f"/repos/{other.repository}/pulls/{other.pr}", {"state": "closed"}
        )
        code, _, stderr = self.run_cli(self.base_argv(manifest) + ["--apply"])
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 1)

    def test_self_channel_policy_unreadable_cancels_post(self) -> None:
        policy = channel(
            "manage-self",
            repository=MANAGE_REPO,
            pr=7,
            head_ref="feat/policy-wave",
            allowed_paths=("manual-dev-channels.yml",),
        )
        self.setup_channel(policy, file_names=["manual-dev-channels.yml"])
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(self.base_argv(manifest) + ["--apply"])
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        self.assertIn("policy ветки не читается", json.loads(stdout)["reason"])

    def test_self_channel_wrapped_base64_is_decoded(self) -> None:
        # GitHub отдаёт contents API base64 с переводами строк каждые ~60
        # символов: строгий decode без снятия whitespace ломал self-канал.
        policy = channel(
            "manage-self",
            repository=MANAGE_REPO,
            pr=7,
            head_ref="feat/policy-wave",
            allowed_paths=("manual-dev-channels.yml",),
        )
        self.setup_channel(policy, file_names=["manual-dev-channels.yml"])
        payload = contents_payload(policy_document(policy))
        encoded = payload["content"]
        payload["content"] = (
            "\n".join(encoded[i:i + 60] for i in range(0, len(encoded), 60))
            + "\n"
        )
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml",
            payload,
        )
        manifest = self.write_manifest(policy)
        code, _, stderr = self.run_cli(self.base_argv(manifest) + ["--apply"])
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 1)
        self.assertEqual(self.app.posts[0][1]["ref"], "main")

    def test_limit_caps_number_of_evaluated_channels(self) -> None:
        first = channel("aaa", pr=1)
        second = channel("bbb", pr=2, head_ref="manual/second")
        self.setup_channel(first, state="closed")
        self.setup_channel(second)
        manifest = self.write_manifest(first, second)
        code, stdout, _ = self.run_cli(
            self.base_argv(manifest) + ["--dry-run", "--limit", "1"]
        )
        self.assertEqual(code, 0)
        plan = json.loads(stdout)
        self.assertEqual(len(plan["decisions"]), 1)
        self.assertEqual(plan["decisions"][0]["channel_id"], "aaa")
        self.assertFalse(
            any("/pulls/2" in path for path in self.reader.gets),
            "второй канал не должен читаться при --limit 1",
        )


# ------------------------------------------------------------ lane mapping
class LaneParsingTest(unittest.TestCase):
    REPO = "free-autonomy-harness/fah-shell"

    def title(self, lane: str = REPO, channel: str = "fah-shell-1") -> str:
        return f"manual-dev-merge {lane} {channel} {HEAD_SHA}"

    def test_run_name_is_read_from_display_title(self) -> None:
        self.assertEqual(
            mt.parse_run_lane({"display_title": self.title()}), self.REPO
        )

    def test_run_name_falls_back_to_name(self) -> None:
        self.assertEqual(mt.parse_run_lane({"name": self.title()}), self.REPO)

    def test_display_title_wins_over_workflow_name(self) -> None:
        run = {
            "display_title": self.title(),
            "name": "manage / manual-dev-merge",
        }
        self.assertEqual(mt.parse_run_lane(run), self.REPO)

    def test_unrecognized_titles_are_none(self) -> None:
        for run in (
            {},
            {"name": "manage / manual-dev-merge"},
            {"display_title": "Merge pull request #1 from owner/branch"},
            {"display_title": "manual-dev-merge"},
            {"display_title": f"manual-dev-merge not-a-lane fah-shell-1 {HEAD_SHA}"},
            {"display_title": f"manual-dev-merge owner/repo/extra fah-shell-1 {HEAD_SHA}"},
            {"display_title": f"manual_dev_merge {self.REPO} fah-shell-1 {HEAD_SHA}"},
        ):
            with self.subTest(run=run):
                self.assertIsNone(mt.parse_run_lane(run))

    def test_occupancy_maps_only_active_runs(self) -> None:
        runs = [
            {"id": 1, "status": "in_progress", "display_title": self.title()},
            {
                "id": 2,
                "status": "queued",
                "display_title": self.title("free-autonomy-harness/fah-docs"),
            },
            {
                "id": 3,
                "status": "completed",
                "conclusion": "success",
                "display_title": self.title("free-autonomy-harness/fah-work"),
            },
        ]
        occupancy = mt.lane_occupancy(runs)
        self.assertFalse(occupancy.block_all)
        self.assertEqual(occupancy.run_ids, (1, 2))
        self.assertTrue(occupancy.is_busy(self.REPO))
        # Регистр не делает полосу свободной: merger различает Owner/Repo.
        self.assertTrue(occupancy.is_busy("Free-Autonomy-Harness/FAH-Docs"))
        self.assertFalse(occupancy.is_busy("free-autonomy-harness/fah-work"))

    def test_legacy_active_run_without_lane_blocks_all(self) -> None:
        runs = [
            {"id": 55, "status": "in_progress", "name": "manage / manual-dev-merge"},
            {"id": 56, "status": "queued", "display_title": self.title()},
        ]
        occupancy = mt.lane_occupancy(runs)
        self.assertTrue(occupancy.block_all)
        self.assertTrue(occupancy.is_busy(self.REPO))
        self.assertTrue(occupancy.is_busy("free-autonomy-harness/fah-docs"))

    def test_occupancy_counts_active_runs_per_lane(self) -> None:
        runs = [
            {"id": 1, "status": "in_progress", "display_title": self.title()},
            {"id": 2, "status": "queued", "display_title": self.title()},
        ]
        occupancy = mt.lane_occupancy(runs)
        self.assertEqual(occupancy.lane_count(self.REPO), 2)
        # Default-лимит 1: одна lane с двумя runs занята, как и раньше.
        self.assertTrue(occupancy.is_busy(self.REPO))
        self.assertTrue(occupancy.is_busy(self.REPO, limit=2))
        self.assertFalse(occupancy.is_busy(self.REPO, limit=3))
        self.assertEqual(occupancy.remaining(self.REPO, 2), 0)
        self.assertEqual(occupancy.remaining(self.REPO, 3), 1)

    def test_run_channel_is_read_from_display_title(self) -> None:
        self.assertEqual(
            mt.parse_run_channel({"display_title": self.title()}), "fah-shell-1"
        )

    def test_run_channel_falls_back_to_name(self) -> None:
        self.assertEqual(
            mt.parse_run_channel({"name": self.title()}), "fah-shell-1"
        )

    def test_unrecognized_titles_have_no_channel(self) -> None:
        for run in (
            {},
            {"name": "manage / manual-dev-merge"},
            {"display_title": "manual-dev-merge"},
            {"display_title": f"manual-dev-merge {self.REPO}"},
            {"display_title": f"manual-dev-merge not-a-lane fah-shell-1 {HEAD_SHA}"},
            {"display_title": "Merge pull request #1 from owner/branch"},
        ):
            with self.subTest(run=run):
                self.assertIsNone(mt.parse_run_channel(run))

    def test_channel_occupancy_maps_only_active_runs(self) -> None:
        runs = [
            {"id": 1, "status": "in_progress", "display_title": self.title()},
            {"id": 2, "status": "queued", "display_title": self.title()},
            {
                "id": 3,
                "status": "completed",
                "conclusion": "success",
                "display_title": self.title(),
            },
            {
                "id": 4,
                "status": "waiting",
                "display_title": self.title(channel="fah-docs-2"),
            },
            {"id": 5, "status": "in_progress", "name": "manage / manual-dev-merge"},
        ]
        self.assertEqual(
            mt.channel_occupancy(runs),
            {"fah-shell-1": (1, 2), "fah-docs-2": (4,)},
        )


# ------------------------------------------------- lane concurrency config
class LaneConcurrencyConfigTest(unittest.TestCase):
    def test_unset_or_empty_means_default(self) -> None:
        self.assertEqual(mt.merger_lane_concurrency({}), 1)
        self.assertEqual(
            mt.merger_lane_concurrency({mt.LANE_CONCURRENCY_ENV: ""}), 1
        )
        self.assertEqual(
            mt.merger_lane_concurrency({mt.LANE_CONCURRENCY_ENV: "   "}), 1
        )

    def test_positive_value_is_used(self) -> None:
        self.assertEqual(
            mt.merger_lane_concurrency({mt.LANE_CONCURRENCY_ENV: "2"}), 2
        )
        # Значение не хардкодится: конфиг задаёт и другие положительные числа.
        self.assertEqual(
            mt.merger_lane_concurrency({mt.LANE_CONCURRENCY_ENV: " 3 "}), 3
        )

    def test_invalid_values_fall_back_to_default_with_warning(self) -> None:
        for raw in ("garbage", "0", "-3", "2.5"):
            with self.subTest(raw=raw):
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    value = mt.merger_lane_concurrency(
                        {mt.LANE_CONCURRENCY_ENV: raw}
                    )
                self.assertEqual(value, mt.DEFAULT_LANE_CONCURRENCY)
                self.assertIn("WARNING", stderr.getvalue())
                self.assertIn(mt.LANE_CONCURRENCY_ENV, stderr.getvalue())


# ------------------------------------------- unavailable retries config
class UnavailableRetriesConfigTest(unittest.TestCase):
    def test_unset_or_empty_means_default(self) -> None:
        self.assertEqual(mt.max_unavailable_retries({}), 2)
        self.assertEqual(
            mt.max_unavailable_retries({mt.UNAVAILABLE_RETRIES_ENV: ""}), 2
        )
        self.assertEqual(
            mt.max_unavailable_retries({mt.UNAVAILABLE_RETRIES_ENV: "   "}), 2
        )

    def test_non_negative_value_is_used(self) -> None:
        self.assertEqual(
            mt.max_unavailable_retries({mt.UNAVAILABLE_RETRIES_ENV: "3"}), 3
        )
        # 0 -- повторы выключены, тоже валидная политика.
        self.assertEqual(
            mt.max_unavailable_retries({mt.UNAVAILABLE_RETRIES_ENV: " 0 "}), 0
        )

    def test_invalid_values_fall_back_to_default_with_warning(self) -> None:
        for raw in ("garbage", "-1", "2.5"):
            with self.subTest(raw=raw):
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    value = mt.max_unavailable_retries(
                        {mt.UNAVAILABLE_RETRIES_ENV: raw}
                    )
                self.assertEqual(value, mt.DEFAULT_MAX_UNAVAILABLE_RETRIES)
                self.assertIn("WARNING", stderr.getvalue())
                self.assertIn(mt.UNAVAILABLE_RETRIES_ENV, stderr.getvalue())


# ------------------------------------------------------- self-retry config
class RetryConfigTest(unittest.TestCase):
    def test_unset_or_empty_means_default(self) -> None:
        self.assertEqual(mt.retry_budget_seconds({}), 900.0)
        self.assertEqual(mt.retry_budget_seconds({mt.RETRY_BUDGET_ENV: ""}), 900.0)
        self.assertEqual(mt.retry_interval_seconds({}), 120.0)
        self.assertEqual(
            mt.retry_interval_seconds({mt.RETRY_INTERVAL_ENV: "  "}), 120.0
        )

    def test_non_negative_budget_is_used(self) -> None:
        self.assertEqual(
            mt.retry_budget_seconds({mt.RETRY_BUDGET_ENV: "300"}), 300.0
        )
        # 0 -- self-retry выключен, тоже валидная политика.
        self.assertEqual(
            mt.retry_budget_seconds({mt.RETRY_BUDGET_ENV: " 0 "}), 0.0
        )
        self.assertEqual(
            mt.retry_interval_seconds({mt.RETRY_INTERVAL_ENV: "45"}), 45.0
        )

    def test_invalid_values_fall_back_to_default_with_warning(self) -> None:
        for raw in ("garbage", "-1"):
            with self.subTest(raw=raw):
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    value = mt.retry_budget_seconds({mt.RETRY_BUDGET_ENV: raw})
                self.assertEqual(value, mt.DEFAULT_RETRY_BUDGET_SECONDS)
                self.assertIn("WARNING", stderr.getvalue())
                self.assertIn(mt.RETRY_BUDGET_ENV, stderr.getvalue())
        for raw in ("garbage", "0", "-5"):
            with self.subTest(raw=raw):
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    value = mt.retry_interval_seconds({mt.RETRY_INTERVAL_ENV: raw})
                self.assertEqual(value, mt.DEFAULT_RETRY_INTERVAL_SECONDS)
                self.assertIn("WARNING", stderr.getvalue())
                self.assertIn(mt.RETRY_INTERVAL_ENV, stderr.getvalue())


class CycleBudgetConfigTest(unittest.TestCase):
    def test_default_and_zero(self) -> None:
        self.assertEqual(
            mt.cycle_budget_seconds({}), mt.DEFAULT_CYCLE_BUDGET_SECONDS
        )
        self.assertEqual(mt.cycle_budget_seconds({mt.CYCLE_BUDGET_ENV: ""}), 1200.0)
        self.assertEqual(
            mt.cycle_budget_seconds({mt.CYCLE_BUDGET_ENV: "300"}), 300.0
        )
        self.assertEqual(
            mt.cycle_budget_seconds({mt.CYCLE_BUDGET_ENV: " 0 "}), 0.0
        )

    def test_invalid_falls_back_with_warning(self) -> None:
        for raw in ("garbage", "-1"):
            with self.subTest(raw=raw):
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    value = mt.cycle_budget_seconds({mt.CYCLE_BUDGET_ENV: raw})
                self.assertEqual(value, mt.DEFAULT_CYCLE_BUDGET_SECONDS)
                self.assertIn("WARNING", stderr.getvalue())
                self.assertIn(mt.CYCLE_BUDGET_ENV, stderr.getvalue())


# ------------------------------------------------- retry policy (PR-M1)
class RetryPolicyConfigTest(unittest.TestCase):
    """Декларативные cap'ы: fah.config.yml дефолты, env override, мусор."""

    def policy(self, env: dict[str, str] | None = None) -> mt.RetryPolicy:
        return mt.retry_policy(env or {}, config_path="/nonexistent/fah.config.yml")

    def test_defaults(self) -> None:
        policy = self.policy()
        self.assertEqual(policy, mt.RetryPolicy())
        self.assertEqual(policy.max_merger_attempts, 2)
        self.assertEqual(policy.max_pre_review_retries, 2)
        self.assertEqual(policy.max_merge_failure_retries, 1)
        self.assertEqual(policy.max_native_reruns, 1)
        self.assertEqual(
            policy.native_retryable_conclusions,
            ("cancelled", "timed_out", "startup_failure"),
        )
        self.assertEqual(policy.max_producer_attempts, 2)
        self.assertEqual(policy.producer_attempts_cooldown_minutes, 60.0)
        self.assertEqual(policy.producer_pending_ttl_minutes, 30.0)
        self.assertEqual(policy.producer_dispatch_limit, 1)
        self.assertEqual(policy.retry_backoff_seconds, 60.0)
        self.assertFalse(policy.train_wait_after_dispatch)

    def test_env_overrides_every_knob(self) -> None:
        policy = self.policy(
            {
                mt.MERGER_ATTEMPTS_ENV: "4",
                mt.PRE_REVIEW_RETRIES_ENV: "0",
                mt.MERGE_FAILURE_RETRIES_ENV: "3",
                mt.NATIVE_RERUNS_ENV: "2",
                mt.NATIVE_RETRYABLE_CONCLUSIONS_ENV: "timed_out, CANCELLED",
                mt.PRODUCER_ATTEMPTS_ENV: "5",
                mt.PRODUCER_ATTEMPTS_COOLDOWN_ENV: "45",
                mt.PRODUCER_PENDING_TTL_ENV: "15",
                mt.PRODUCER_DISPATCH_LIMIT_ENV: "2",
                mt.RETRY_BACKOFF_ENV: "30",
                mt.TRAIN_WAIT_AFTER_DISPATCH_ENV: "true",
            }
        )
        self.assertEqual(policy.max_merger_attempts, 4)
        self.assertEqual(policy.max_pre_review_retries, 0)
        self.assertEqual(policy.max_merge_failure_retries, 3)
        self.assertEqual(policy.max_native_reruns, 2)
        self.assertEqual(
            policy.native_retryable_conclusions, ("timed_out", "cancelled")
        )
        self.assertEqual(policy.max_producer_attempts, 5)
        self.assertEqual(policy.producer_attempts_cooldown_minutes, 45.0)
        self.assertEqual(policy.producer_pending_ttl_minutes, 15.0)
        self.assertEqual(policy.producer_dispatch_limit, 2)
        self.assertEqual(policy.retry_backoff_seconds, 30.0)
        self.assertTrue(policy.train_wait_after_dispatch)

    def test_empty_values_keep_declarative_defaults(self) -> None:
        empty = {
            name: ""
            for name in (
                mt.MERGER_ATTEMPTS_ENV,
                mt.PRE_REVIEW_RETRIES_ENV,
                mt.MERGE_FAILURE_RETRIES_ENV,
                mt.NATIVE_RERUNS_ENV,
                mt.NATIVE_RETRYABLE_CONCLUSIONS_ENV,
                mt.PRODUCER_ATTEMPTS_ENV,
                mt.PRODUCER_ATTEMPTS_COOLDOWN_ENV,
                mt.PRODUCER_PENDING_TTL_ENV,
                mt.PRODUCER_DISPATCH_LIMIT_ENV,
                mt.RETRY_BACKOFF_ENV,
                mt.TRAIN_WAIT_AFTER_DISPATCH_ENV,
            )
        }
        self.assertEqual(self.policy(empty), mt.RetryPolicy())

    def test_garbage_falls_back_to_default_with_warning(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            policy = self.policy(
                {
                    mt.MERGER_ATTEMPTS_ENV: "garbage",
                    mt.PRE_REVIEW_RETRIES_ENV: "-1",
                    mt.RETRY_BACKOFF_ENV: "nan",
                    mt.NATIVE_RETRYABLE_CONCLUSIONS_ENV: "exploded",
                    mt.TRAIN_WAIT_AFTER_DISPATCH_ENV: "maybe",
                }
            )
        self.assertEqual(policy, mt.RetryPolicy())
        self.assertIn("WARNING", stderr.getvalue())
        self.assertIn(mt.MERGER_ATTEMPTS_ENV, stderr.getvalue())

    def test_legacy_unavailable_name_is_alias(self) -> None:
        self.assertEqual(
            self.policy({mt.UNAVAILABLE_RETRIES_ENV: "3"}).max_merger_attempts,
            3,
        )
        self.assertEqual(
            self.policy(
                {
                    mt.UNAVAILABLE_RETRIES_ENV: "3",
                    mt.MERGER_ATTEMPTS_ENV: "5",
                }
            ).max_merger_attempts,
            5,
        )

    def test_backoff_is_exponential_with_cap(self) -> None:
        policy = mt.RetryPolicy(retry_backoff_seconds=60)
        self.assertEqual(policy.backoff_for(1), 60)
        self.assertEqual(policy.backoff_for(2), 120)
        self.assertEqual(policy.backoff_for(3), 240)
        self.assertEqual(policy.backoff_for(4), mt.MAX_RETRY_BACKOFF_SECONDS)
        self.assertEqual(policy.backoff_for(50), mt.MAX_RETRY_BACKOFF_SECONDS)

    def test_unsafe_conclusions_are_ignored_with_warning(self) -> None:
        # failure/success через env не включаются: матрица разрешает rerun
        # только для cancelled/timed_out/startup_failure.
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            policy = self.policy(
                {
                    mt.NATIVE_RETRYABLE_CONCLUSIONS_ENV: (
                        "failure,success,cancelled"
                    )
                }
            )
        self.assertEqual(policy.native_retryable_conclusions, ("cancelled",))
        self.assertIn("WARNING", stderr.getvalue())
        with redirect_stderr(io.StringIO()):
            only_unsafe = self.policy(
                {mt.NATIVE_RETRYABLE_CONCLUSIONS_ENV: "failure"}
            )
        self.assertEqual(
            only_unsafe.native_retryable_conclusions,
            mt.DEFAULT_NATIVE_RETRYABLE_CONCLUSIONS,
        )

    def test_retry_after_header_wins_over_exponential(self) -> None:
        policy = mt.RetryPolicy(retry_backoff_seconds=60)
        error = GitHubError(429, "rate limited")
        self.assertEqual(mt.retry_delay_seconds(error, policy), 60)
        error.retry_after = 7  # type: ignore[attr-defined]
        self.assertEqual(mt.retry_delay_seconds(error, policy), 7)

    def test_canonical_config_defaults_match_builtins(self) -> None:
        doc = yaml.safe_load((ROOT / "fah.config.yml").read_text(encoding="utf-8"))
        retry_section = doc["merge"]["retry"]
        self.assertEqual(
            set(retry_section),
            {
                mt.MERGER_ATTEMPTS_ENV,
                mt.PRE_REVIEW_RETRIES_ENV,
                mt.MERGE_FAILURE_RETRIES_ENV,
                mt.NATIVE_RERUNS_ENV,
                mt.NATIVE_RETRYABLE_CONCLUSIONS_ENV,
                mt.PRODUCER_ATTEMPTS_ENV,
                mt.PRODUCER_ATTEMPTS_COOLDOWN_ENV,
                mt.PRODUCER_PENDING_TTL_ENV,
                mt.PRODUCER_DISPATCH_LIMIT_ENV,
                mt.RETRY_BACKOFF_ENV,
                mt.TRAIN_WAIT_AFTER_DISPATCH_ENV,
            },
        )
        # Пустое окружение -> ровно дефолты fah.config.yml == встроенные.
        self.assertEqual(mt.retry_policy({}), mt.RetryPolicy())


# ----------------------------------------------------------- runs listing
class WorkflowRunsListingTest(MergeTrainTestCase):
    URL = (
        f"/repos/{MANAGE_REPO}/actions/workflows/"
        f"{mt.MERGER_WORKFLOW_FILE}/runs"
    )

    def test_full_listing_follows_pages_to_the_end(self) -> None:
        # Верхнее окно в 10 runs теряло active run со второй страницы:
        # occupancy обязана видеть ВСЕ runs, а не только свежие.
        active = {
            "id": 101,
            "status": "in_progress",
            "conclusion": None,
            "display_title": (
                "manual-dev-merge free-autonomy-harness/fah-shell "
                f"shell {HEAD_SHA}"
            ),
        }
        self.reader.on_get(
            self.URL,
            runs_pages_handler(
                {1: completed_runs(1, 100), 2: [active]}, total_count=101
            ),
        )
        runs, complete = mt.list_workflow_runs(
            self.reader, MANAGE_REPO, mt.MERGER_WORKFLOW_FILE
        )
        self.assertTrue(complete)
        self.assertEqual([run["id"] for run in runs], list(range(1, 102)))
        self.assertTrue(
            mt.lane_occupancy(runs).is_busy("free-autonomy-harness/fah-shell")
        )

    def test_page_cap_without_total_count_is_incomplete(self) -> None:
        self.reader.on_get(
            self.URL,
            runs_pages_handler(
                {1: completed_runs(1, 100), 2: completed_runs(101, 100)}
            ),
        )
        with mock.patch.object(mt, "MAX_RUN_PAGES", 2):
            runs, complete = mt.list_workflow_runs(
                self.reader, MANAGE_REPO, mt.MERGER_WORKFLOW_FILE
            )
        self.assertFalse(complete)
        self.assertEqual(len(runs), 200)

    def test_page_cap_with_total_count_is_complete(self) -> None:
        self.reader.on_get(
            self.URL,
            runs_pages_handler({1: completed_runs(1, 100)}, total_count=100),
        )
        with mock.patch.object(mt, "MAX_RUN_PAGES", 1):
            runs, complete = mt.list_workflow_runs(
                self.reader, MANAGE_REPO, mt.MERGER_WORKFLOW_FILE
            )
        self.assertTrue(complete)
        self.assertEqual(len(runs), 100)

    def test_bounded_window_still_trims(self) -> None:
        self.reader.on_get(
            self.URL, runs_pages_handler({1: completed_runs(1, 100)})
        )
        runs, _ = mt.list_workflow_runs(
            self.reader, MANAGE_REPO, mt.MERGER_WORKFLOW_FILE, max_runs=10
        )
        self.assertEqual(len(runs), 10)

    def test_active_listing_ignores_completed_history_overflow(self) -> None:
        # Регрессия: >MAX_RUN_PAGES страниц completed-истории не должны
        # блокировать lane -- occupancy нужны только active runs, и их
        # status-список полон даже при огромной истории.
        active = {
            "id": 9999,
            "status": "in_progress",
            "conclusion": None,
            "display_title": (
                "manual-dev-merge free-autonomy-harness/fah-shell "
                f"shell {HEAD_SHA}"
            ),
        }
        self.reader.on_get(
            self.URL,
            runs_pages_handler(
                {1: completed_runs(1, 100), 2: completed_runs(101, 100), 3: [active]},
                total_count=201,
            ),
        )
        with mock.patch.object(mt, "MAX_RUN_PAGES", 2):
            runs, complete = mt.list_active_workflow_runs(
                self.reader, MANAGE_REPO, mt.MERGER_WORKFLOW_FILE
            )
        self.assertTrue(complete)
        self.assertEqual([run["id"] for run in runs], [9999])
        self.assertTrue(
            mt.lane_occupancy(runs).is_busy("free-autonomy-harness/fah-shell")
        )

    def test_truncated_listing_blocks_every_lane(self) -> None:
        occupancy = mt.lane_occupancy([], truncated=True)
        self.assertTrue(occupancy.is_busy("free-autonomy-harness/fah-shell"))
        self.assertIn(
            "неполон",
            mt.lane_busy_reason("free-autonomy-harness/fah-shell", occupancy),
        )


# ----------------------------------------------------------- parallel lanes
class ParallelLanesTest(MergeTrainTestCase):
    def test_two_free_lanes_dispatch_two_mergers(self) -> None:
        shell = channel(
            "shell", repository="free-autonomy-harness/fah-shell", pr=1
        )
        docs = channel(
            "docs",
            repository="free-autonomy-harness/fah-docs",
            pr=2,
            head_ref="manual/docs",
        )
        self.setup_channel(shell)
        self.setup_channel(docs)
        manifest = self.write_manifest(shell, docs)
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 2)
        # Каналы оцениваются в порядке channel_id (docs < shell).
        self.assertEqual(
            [data["inputs"]["lane"] for _, data in self.app.posts],
            [docs.repository, shell.repository],
        )
        plan = json.loads(stdout)
        self.assertEqual(plan["busy_lanes"], [])
        self.assertFalse(plan["lanes_blocked_all"])
        self.assertEqual(plan["selected"], ["docs", "shell"])

    def test_busy_lane_is_skipped_while_other_lane_dispatches(self) -> None:
        shell = channel(
            "shell", repository="free-autonomy-harness/fah-shell", pr=1
        )
        docs = channel(
            "docs",
            repository="free-autonomy-harness/fah-docs",
            pr=2,
            head_ref="manual/docs",
        )
        self.setup_channel(shell)
        self.setup_channel(docs)
        self.set_runs(
            [
                {
                    "id": 55,
                    "status": "in_progress",
                    "conclusion": None,
                    "display_title": (
                        f"manual-dev-merge {shell.repository} shell {HEAD_SHA}"
                    ),
                }
            ]
        )
        manifest = self.write_manifest(shell, docs)
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 1)
        self.assertEqual(
            self.app.posts[0][1]["inputs"]["lane"], docs.repository
        )
        plan = json.loads(stdout)
        self.assertEqual(plan["busy_lanes"], [shell.repository])
        self.assertEqual(plan["selected"], ["docs"])

    def test_active_run_beyond_first_page_still_blocks_its_lane(self) -> None:
        # Регресс: окно в 10 runs не видело старый active run, и dispatch в
        # занятую lane отменял его pending. Полная выборка видит 2-ю страницу.
        shell = channel(
            "shell", repository="free-autonomy-harness/fah-shell", pr=1
        )
        docs = channel(
            "docs",
            repository="free-autonomy-harness/fah-docs",
            pr=2,
            head_ref="manual/docs",
        )
        self.setup_channel(shell)
        self.setup_channel(docs)
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/actions/workflows/"
            f"{mt.MERGER_WORKFLOW_FILE}/runs",
            runs_pages_handler(
                {
                    1: completed_runs(1, 100),
                    2: [
                        {
                            "id": 999,
                            "status": "in_progress",
                            "conclusion": None,
                            "display_title": (
                                f"manual-dev-merge {shell.repository} "
                                f"shell {HEAD_SHA}"
                            ),
                        }
                    ],
                },
                total_count=101,
            ),
        )
        manifest = self.write_manifest(shell, docs)
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply", "--run-history", "0"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(
            [data["inputs"]["lane"] for _, data in self.app.posts],
            [docs.repository],
        )
        plan = json.loads(stdout)
        self.assertEqual(plan["busy_lanes"], [shell.repository])

    def test_truncated_runs_listing_blocks_all_dispatch(self) -> None:
        # Нельзя доказать, что lane свободна: хвост списка runs обрезан
        # лимитом страниц -> консервативный block_all, ни одного POST.
        shell = channel(
            "shell", repository="free-autonomy-harness/fah-shell", pr=1
        )
        docs = channel(
            "docs",
            repository="free-autonomy-harness/fah-docs",
            pr=2,
            head_ref="manual/docs",
        )
        self.setup_channel(shell)
        self.setup_channel(docs)
        def truncated_active_handler(path: str) -> dict:
            query = parse_qs(urlparse(path).query)
            page = int((query.get("page") or ["1"])[0])
            status = (query.get("status") or [None])[0]
            if status != "in_progress":
                return {"workflow_runs": [], "total_count": 0}
            runs = [
                {
                    "id": i,
                    "status": "in_progress",
                    "conclusion": None,
                    "display_title": (
                        "manual-dev-merge free-autonomy-harness/fah-shell "
                        f"shell {HEAD_SHA}"
                    ),
                }
                for i in range(1, 102)
            ]
            return {
                "workflow_runs": runs[:100] if page == 1 else runs[100:],
                "total_count": 101,
            }

        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/actions/workflows/"
            f"{mt.MERGER_WORKFLOW_FILE}/runs",
            truncated_active_handler,
        )
        manifest = self.write_manifest(shell, docs)
        with mock.patch.object(mt, "MAX_RUN_PAGES", 1):
            code, stdout, _ = self.run_cli(
                self.base_argv(manifest) + ["--apply", "--run-history", "0"]
            )
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertTrue(plan["lanes_blocked_all"])
        self.assertIn("неполон", plan["reason"])

    def test_legacy_active_run_without_run_name_blocks_all_lanes(self) -> None:
        shell = channel(
            "shell", repository="free-autonomy-harness/fah-shell", pr=1
        )
        docs = channel(
            "docs",
            repository="free-autonomy-harness/fah-docs",
            pr=2,
            head_ref="manual/docs",
        )
        self.setup_channel(shell)
        self.setup_channel(docs)
        self.set_runs(
            [
                {
                    "id": 55,
                    "status": "in_progress",
                    "conclusion": None,
                    "name": "manage / manual-dev-merge",
                }
            ]
        )
        manifest = self.write_manifest(shell, docs)
        code, stdout, _ = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertTrue(plan["lanes_blocked_all"])
        self.assertIn("уже active", plan["reason"])
        self.assertIn("консервативно", plan["reason"])

    def test_no_more_than_one_dispatch_per_lane(self) -> None:
        first = channel(
            "first", repository="free-autonomy-harness/fah-shell", pr=1
        )
        second = channel(
            "second",
            repository="free-autonomy-harness/fah-shell",
            pr=2,
            head_ref="manual/second",
        )
        self.setup_channel(first)
        self.setup_channel(second, sha=OTHER_SHA)
        manifest = self.write_manifest(first, second)
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 1)
        plan = json.loads(stdout)
        # Оба канала оценены и готовы, но lane одна -> выбран только первый.
        self.assertEqual(plan["ready"], ["first", "second"])
        self.assertEqual(plan["selected"], ["first"])

    def test_wait_mode_keeps_single_merger_dispatch(self) -> None:
        shell = channel(
            "shell", repository="free-autonomy-harness/fah-shell", pr=1
        )
        docs = channel(
            "docs",
            repository="free-autonomy-harness/fah-docs",
            pr=2,
            head_ref="manual/docs",
        )
        self.setup_channel(shell)
        self.setup_channel(docs)
        manifest = self.write_manifest(shell, docs)
        code, stdout, _ = self.run_cli(
            self.base_argv(manifest)
            + ["--apply", "--wait", "--wait-timeout", "0"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(self.app.posts), 1)
        self.assertTrue(json.loads(stdout)["waited"]["timeout"])


# ------------------------------------------------- lane concurrency limit
class LaneConcurrencyTest(MergeTrainTestCase):
    REPO = "free-autonomy-harness/fah-shell"

    def run_apply(
        self, manifest: str, env: dict[str, str] | None = None
    ) -> tuple[int, str, str]:
        with mock.patch.dict(os.environ, env or {}):
            return self.run_cli(self.base_argv(manifest) + ["--apply"])

    def same_repo_channels(self) -> tuple[mdm.ChannelPolicy, mdm.ChannelPolicy]:
        first = channel("first", repository=self.REPO, pr=1)
        second = channel(
            "second", repository=self.REPO, pr=2, head_ref="manual/second"
        )
        self.setup_channel(first)
        self.setup_channel(second, sha=OTHER_SHA)
        return first, second

    def active_run(self, run_id: int) -> dict:
        return {
            "id": run_id,
            "status": "in_progress",
            "conclusion": None,
            # Канал не из manifest: проверяется ёмкость lane, а не дедуп канала.
            "display_title": f"manual-dev-merge {self.REPO} other {HEAD_SHA}",
        }

    def test_env_two_dispatches_two_prs_of_one_repo(self) -> None:
        first, second = self.same_repo_channels()
        manifest = self.write_manifest(first, second)
        code, stdout, stderr = self.run_apply(
            manifest, {mt.LANE_CONCURRENCY_ENV: "2"}
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 2)
        lanes = [data["inputs"]["lane"] for _, data in self.app.posts]
        self.assertEqual(lanes, [self.REPO, self.REPO])
        dispatches = [
            (data["inputs"]["channel_id"], data["inputs"]["expected_head_sha"])
            for _, data in self.app.posts
        ]
        self.assertEqual(dispatches, [("first", HEAD_SHA), ("second", OTHER_SHA)])
        plan = json.loads(stdout)
        self.assertEqual(plan["lane_concurrency"], 2)
        self.assertEqual(plan["lane_capacity"], {self.REPO: 2})
        self.assertEqual(plan["selected"], ["first", "second"])

    def test_env_two_does_not_duplicate_same_pr(self) -> None:
        first = channel("first", repository=self.REPO, pr=1)
        second = channel("second", repository=self.REPO, pr=1)
        self.setup_channel(first)
        self.setup_channel(second)
        manifest = self.write_manifest(first, second)
        code, stdout, stderr = self.run_apply(
            manifest, {mt.LANE_CONCURRENCY_ENV: "2"}
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 1)
        self.assertEqual(json.loads(stdout)["selected"], ["first"])

    def test_env_two_does_not_duplicate_same_head(self) -> None:
        first = channel("first", repository=self.REPO, pr=1)
        second = channel(
            "second", repository=self.REPO, pr=2, head_ref="manual/second"
        )
        self.setup_channel(first)
        self.setup_channel(second, sha=HEAD_SHA)
        manifest = self.write_manifest(first, second)
        code, stdout, stderr = self.run_apply(
            manifest, {mt.LANE_CONCURRENCY_ENV: "2"}
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 1)
        self.assertEqual(json.loads(stdout)["selected"], ["first"])

    def test_duplicate_pr_picks_channel_matching_diff(self) -> None:
        # Два enabled-канала на один PR. У первого нет ограничения путей
        # (allowed_paths=None), у второго -- точное совпадение с файлами PR.
        # Train должен выбрать второй, а не первый по порядку.
        first = channel("first", repository=self.REPO, pr=1)
        second = channel(
            "second",
            repository=self.REPO,
            pr=1,
            allowed_paths=("src/app.py", "lib/x.py"),
        )
        self.setup_channel(first)
        self.setup_channel(second)
        manifest = self.write_manifest(first, second)
        code, stdout, stderr = self.run_apply(manifest)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 1)
        path, data = self.app.posts[0]
        self.assertEqual(data["inputs"]["channel_id"], "second")
        plan = json.loads(stdout)
        self.assertEqual(plan["selected"], ["second"])
        self.assertEqual(plan["ready"], ["first", "second"])

    def test_duplicate_pr_both_match_diff_is_fail_closed(self) -> None:
        # Два канала на один PR, оба allowed_paths совпадают с diff PR --
        # неопределённость: fail-closed skip с причиной, перечисляющей оба id.
        first = channel(
            "first", repository=self.REPO, pr=1, allowed_paths=("src/app.py", "lib/x.py")
        )
        second = channel(
            "second",
            repository=self.REPO,
            pr=1,
            allowed_paths=("src/app.py", "lib/x.py"),
        )
        self.setup_channel(first)
        self.setup_channel(second)
        manifest = self.write_manifest(first, second)
        code, stdout, stderr = self.run_apply(manifest)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertEqual(plan["selected"], [])
        self.assertIn("duplicate channels for PR 1: first, second", plan["reason"])
        self.assertTrue(
            any(
                entry["channel_id"] in ("first", "second")
                and "duplicate channels for PR 1" in entry["reason"]
                for entry in plan.get("skipped", [])
            )
        )

    def test_duplicate_pr_no_channel_matches_diff_skip_path_reason(self) -> None:
        # Ни один канал не совпадает с актуальным diff PR -- fail-closed skip
        # с путевой причиной (проверяется логика дедупа напрямую).
        decision_a = mt.Decision(
            channel_id="a",
            action="dispatch_merger",
            reason="test",
            repository=self.REPO,
            pr=1,
            head_sha=HEAD_SHA,
            dispatch_ref="main",
        )
        decision_b = mt.Decision(
            channel_id="b",
            action="dispatch_merger",
            reason="test",
            repository=self.REPO,
            pr=1,
            head_sha=HEAD_SHA,
            dispatch_ref="main",
        )
        policies = {
            "a": channel("a", repository=self.REPO, pr=1, allowed_paths=("x",)),
            "b": channel("b", repository=self.REPO, pr=1, allowed_paths=("y",)),
        }
        # Сначала файлы (иначе префикс /pulls/1 перехватит запрос /pulls/1/files).
        self.reader.on_get(
            f"/repos/{self.REPO}/pulls/1/files",
            [file_entry("z")],
        )
        self.reader.on_get(
            f"/repos/{self.REPO}/pulls/1",
            pr_payload(policies["a"], sha=HEAD_SHA),
        )
        chosen, reason = mt._pick_best_for_pr(
            [decision_a, decision_b], policies, self.reader
        )
        self.assertIsNone(chosen)
        self.assertIsNotNone(reason)
        self.assertIn("PR #1", reason)
        self.assertIn("allowed_paths", reason)

    def test_duplicate_pr_one_matching_wins_even_with_unrestricted(self) -> None:
        # Ровно один канал совпадает с diff PR -- выбран он, второй
        # неограниченный канал не мешает.
        decision_a = mt.Decision(
            channel_id="unrestricted",
            action="dispatch_merger",
            reason="test",
            repository=self.REPO,
            pr=1,
            head_sha=HEAD_SHA,
            dispatch_ref="main",
        )
        decision_b = mt.Decision(
            channel_id="matching",
            action="dispatch_merger",
            reason="test",
            repository=self.REPO,
            pr=1,
            head_sha=HEAD_SHA,
            dispatch_ref="main",
        )
        policies = {
            "unrestricted": channel(
                "unrestricted", repository=self.REPO, pr=1, allowed_paths=None
            ),
            "matching": channel(
                "matching", repository=self.REPO, pr=1, allowed_paths=("src/app.py",)
            ),
        }
        # Сначала файлы (иначе префикс /pulls/1 перехватит запрос /pulls/1/files).
        self.reader.on_get(
            f"/repos/{self.REPO}/pulls/1/files",
            [file_entry("src/app.py")],
        )
        self.reader.on_get(
            f"/repos/{self.REPO}/pulls/1",
            pr_payload(policies["matching"], sha=HEAD_SHA),
        )
        chosen, reason = mt._pick_best_for_pr(
            [decision_a, decision_b], policies, self.reader
        )
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen.channel_id, "matching")
        self.assertIsNone(reason)

    def test_invalid_env_falls_back_to_one_dispatch_with_warning(self) -> None:
        first, second = self.same_repo_channels()
        manifest = self.write_manifest(first, second)
        code, stdout, stderr = self.run_apply(
            manifest, {mt.LANE_CONCURRENCY_ENV: "garbage"}
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(self.app.posts), 1)
        self.assertIn("WARNING", stderr)
        self.assertEqual(json.loads(stdout)["lane_concurrency"], 1)

    def test_env_two_with_one_active_run_allows_only_one_more(self) -> None:
        first, second = self.same_repo_channels()
        self.set_runs([self.active_run(55)])
        manifest = self.write_manifest(first, second)
        code, stdout, stderr = self.run_apply(
            manifest, {mt.LANE_CONCURRENCY_ENV: "2"}
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 1)
        plan = json.loads(stdout)
        self.assertEqual(plan["lane_capacity"], {self.REPO: 1})
        self.assertEqual(plan["selected"], ["first"])

    def test_env_two_with_two_active_runs_blocks_lane(self) -> None:
        first, second = self.same_repo_channels()
        self.set_runs([self.active_run(55), self.active_run(56)])
        manifest = self.write_manifest(first, second)
        code, stdout, _ = self.run_apply(
            manifest, {mt.LANE_CONCURRENCY_ENV: "2"}
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertEqual(plan["selected"], [])
        self.assertIn("заняты", plan["reason"])

    def test_env_two_limits_each_repo_independently(self) -> None:
        first = channel("first", repository=self.REPO, pr=1)
        second = channel(
            "second", repository=self.REPO, pr=2, head_ref="manual/second"
        )
        third = channel(
            "third",
            repository="free-autonomy-harness/fah-docs",
            pr=3,
            head_ref="manual/third",
        )
        self.setup_channel(first)
        self.setup_channel(second, sha=OTHER_SHA)
        self.setup_channel(third)
        manifest = self.write_manifest(first, second, third)
        code, stdout, stderr = self.run_apply(
            manifest, {mt.LANE_CONCURRENCY_ENV: "2"}
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 3)
        lanes = [data["inputs"]["lane"] for _, data in self.app.posts]
        self.assertEqual(
            lanes,
            [self.REPO, self.REPO, "free-autonomy-harness/fah-docs"],
        )
        self.assertEqual(
            json.loads(stdout)["selected"], ["first", "second", "third"]
        )

    def test_env_two_wait_mode_keeps_single_dispatch(self) -> None:
        first, second = self.same_repo_channels()
        manifest = self.write_manifest(first, second)
        with mock.patch.dict(os.environ, {mt.LANE_CONCURRENCY_ENV: "2"}):
            code, _, _ = self.run_cli(
                self.base_argv(manifest)
                + ["--apply", "--wait", "--wait-timeout", "0"]
            )
        self.assertEqual(code, 0)
        self.assertEqual(len(self.app.posts), 1)


class SnapPriorityWiringTest(MergeTrainTestCase):
    """Snap -- decision-слой порядка: только перестановка, гейты после."""

    REPO = "free-autonomy-harness/fah-shell"

    def two_lane_channels(self) -> tuple[mdm.ChannelPolicy, mdm.ChannelPolicy]:
        shell = channel("shell", repository=self.REPO, pr=1)
        docs = channel(
            "docs",
            repository="free-autonomy-harness/fah-docs",
            pr=2,
            head_ref="manual/docs",
        )
        self.setup_channel(shell)
        self.setup_channel(docs)
        return shell, docs

    def same_repo_channels(self, count: int) -> list[mdm.ChannelPolicy]:
        shas = [HEAD_SHA, OTHER_SHA, "d" * 40]
        policies = []
        for index in range(count):
            policy = channel(
                f"chan-{index}",
                repository=self.REPO,
                pr=index + 1,
                head_ref=f"manual/chan-{index}",
            )
            self.setup_channel(policy, sha=shas[index])
            policies.append(policy)
        return policies

    def run_with_snap(
        self,
        manifest: str,
        fake,
        env: dict[str, str] | None = None,
    ) -> tuple[int, str, str]:
        with mock.patch.object(mt.snap_priority, "rank_ready", fake):
            with mock.patch.dict(os.environ, env or {}):
                return self.run_cli(self.base_argv(manifest) + ["--apply"])

    def test_snap_none_keeps_deterministic_order(self) -> None:
        shell, docs = self.two_lane_channels()
        manifest = self.write_manifest(shell, docs)
        code, stdout, stderr = self.run_with_snap(
            manifest, lambda state, ids, expected_out=None: None
        )
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["selected"], ["docs", "shell"])
        self.assertFalse(plan["snap"]["used"])
        self.assertEqual(plan["snap"]["order"], ["docs", "shell"])
        self.assertEqual(plan["snap"]["expected"], {})
        self.assertIn("порядок", plan["snap"]["reason"])

    def test_snap_reversed_order_drives_selection(self) -> None:
        shell, docs = self.two_lane_channels()
        manifest = self.write_manifest(shell, docs)
        code, stdout, stderr = self.run_with_snap(manifest, reversed_rank())
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["selected"], ["shell", "docs"])
        self.assertEqual(
            [data["inputs"]["channel_id"] for _, data in self.app.posts],
            ["shell", "docs"],
        )
        self.assertTrue(plan["snap"]["used"])
        self.assertEqual(plan["snap"]["order"], ["shell", "docs"])
        # E из expected_out rank_ready попадают в audit, а не теряются.
        self.assertEqual(plan["snap"]["expected"], {"docs": 1.0, "shell": 0.0})

    def test_snap_exception_falls_back(self) -> None:
        shell, docs = self.two_lane_channels()
        manifest = self.write_manifest(shell, docs)

        def boom(state, ids, expected_out=None):
            raise RuntimeError("Snap down")

        code, stdout, stderr = self.run_with_snap(manifest, boom)
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["selected"], ["docs", "shell"])
        self.assertFalse(plan["snap"]["used"])
        self.assertIn("Snap недоступен", plan["snap"]["reason"])

    def test_snap_duplicate_ids_fall_back_without_exception(self) -> None:
        # Ответ Snap -- контракт «только перестановка»: дубликат id не должен
        # ни падать, ни терять кандидата. Guard обязан вернуть исходный
        # детерминированный порядок и пометить ответ как невалидный.
        shell, docs = self.two_lane_channels()
        manifest = self.write_manifest(shell, docs)
        code, stdout, stderr = self.run_with_snap(
            manifest, lambda state, ids, expected_out=None: [ids[0], ids[0]]
        )
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["selected"], ["docs", "shell"])
        self.assertFalse(plan["snap"]["used"])
        self.assertEqual(plan["snap"]["order"], ["docs", "shell"])
        self.assertIn("не перестановку", plan["snap"]["reason"])

    def test_snap_unknown_id_falls_back_without_exception(self) -> None:
        # Неизвестный id при совпадающей длине: sorted(order) != sorted(ids),
        # guard отсекает его до сборки по by_id (иначе был бы KeyError).
        shell, docs = self.two_lane_channels()
        manifest = self.write_manifest(shell, docs)
        code, stdout, stderr = self.run_with_snap(
            manifest, lambda state, ids, expected_out=None: [ids[0], "ghost"]
        )
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["selected"], ["docs", "shell"])
        self.assertFalse(plan["snap"]["used"])
        self.assertEqual(plan["snap"]["order"], ["docs", "shell"])
        self.assertIn("не перестановку", plan["snap"]["reason"])

    def test_snap_sees_only_ready_candidates_and_policy_metadata(self) -> None:
        shell, docs = self.two_lane_channels()
        closed = channel(
            "closed",
            repository="free-autonomy-harness/fah-work",
            pr=3,
            head_ref="manual/closed",
        )
        self.setup_channel(closed, state="closed")
        manifest = self.write_manifest(shell, docs, closed)
        calls: list = []
        code, _, stderr = self.run_with_snap(manifest, reversed_rank(calls=calls))
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(calls), 1)
        state, ids = calls[0]
        self.assertEqual(ids, ["docs", "shell"])
        self.assertEqual(sorted(state), ["docs", "shell"])
        self.assertEqual(
            set(state["docs"]),
            {
                "channel_id",
                "repository",
                "pr",
                "base_ref",
                "head_ref",
                "issue",
                "lane_remaining",
                "files",
            },
        )
        self.assertNotIn("head_sha", state["docs"])
        self.assertEqual(
            state["docs"]["repository"], "free-autonomy-harness/fah-docs"
        )

    def test_snap_kill_switch_skips_rank(self) -> None:
        shell, docs = self.two_lane_channels()
        manifest = self.write_manifest(shell, docs)

        def never(state, ids, expected_out=None):
            raise AssertionError("Snap не должен вызываться при kill-switch")

        code, stdout, stderr = self.run_with_snap(
            manifest, never, {mt.snap_priority.KILL_SWITCH_ENV: "0"}
        )
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["selected"], ["docs", "shell"])
        self.assertFalse(plan["snap"]["used"])
        self.assertIn("kill-switch", plan["snap"]["reason"])

    def test_snap_order_respects_lane_limit_one(self) -> None:
        policies = self.same_repo_channels(2)
        manifest = self.write_manifest(*policies)
        code, stdout, stderr = self.run_with_snap(manifest, reversed_rank())
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["snap"]["order"], ["chan-1", "chan-0"])
        self.assertEqual(plan["selected"], ["chan-1"])
        self.assertEqual(len(self.app.posts), 1)

    def test_snap_order_cannot_exceed_lane_limit_two(self) -> None:
        policies = self.same_repo_channels(3)
        manifest = self.write_manifest(*policies)
        code, stdout, stderr = self.run_with_snap(
            manifest, reversed_rank(), {mt.LANE_CONCURRENCY_ENV: "2"}
        )
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["lane_capacity"], {self.REPO: 2})
        self.assertEqual(plan["snap"]["order"], ["chan-2", "chan-1", "chan-0"])
        self.assertEqual(plan["selected"], ["chan-2", "chan-1"])
        self.assertEqual(len(self.app.posts), 2)

    def test_per_lane_gate_caps_lane_when_dispatch_budget_is_larger(self) -> None:
        # Дискриминирующий тест per-lane гейта: две lane, у A (shell) capacity
        # 2 и ТРИ готовых кандидата, у B (docs) -- один. dispatch_limit = 4,
        # поэтому внешний лимит сам по себе выбрал бы 3 из A; ровно 2 из A
        # может дать только проверка selected_lane_counts >= lane_capacity.
        shas = [HEAD_SHA, OTHER_SHA, "d" * 40]
        shell = [
            channel(
                f"a-{index}",
                repository=self.REPO,
                pr=index + 1,
                head_ref=f"manual/a-{index}",
            )
            for index in range(3)
        ]
        docs = channel(
            "b-0",
            repository="free-autonomy-harness/fah-docs",
            pr=9,
            head_ref="manual/b-0",
        )
        for policy, sha in zip(shell, shas):
            self.setup_channel(policy, sha=sha)
        self.setup_channel(docs)
        manifest = self.write_manifest(*shell, docs)
        code, stdout, stderr = self.run_with_snap(
            manifest,
            lambda state, ids, expected_out=None: list(ids),
            {mt.LANE_CONCURRENCY_ENV: "2"},
        )
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(
            plan["lane_capacity"],
            {
                self.REPO: 2,
                "free-autonomy-harness/fah-docs": 2,
            },
        )
        self.assertEqual(plan["snap"]["order"], ["a-0", "a-1", "a-2", "b-0"])
        self.assertEqual(plan["selected"], ["a-0", "a-1", "b-0"])
        self.assertNotIn("a-2", plan["selected"])
        self.assertEqual(len(self.app.posts), 3)

    def test_snap_order_cannot_bypass_pr_dedup(self) -> None:
        first = channel("first", repository=self.REPO, pr=1)
        second = channel("second", repository=self.REPO, pr=1)
        self.setup_channel(first)
        self.setup_channel(second)
        manifest = self.write_manifest(first, second)
        code, stdout, stderr = self.run_with_snap(
            manifest, reversed_rank(), {mt.LANE_CONCURRENCY_ENV: "2"}
        )
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["snap"]["order"], ["second", "first"])
        self.assertEqual(plan["selected"], ["second"])
        self.assertEqual(len(self.app.posts), 1)


class DispatchPrecheckLaneTest(MergeTrainTestCase):
    LANE = "free-autonomy-harness/fah-shell"

    def decision(self) -> mt.Decision:
        return mt.Decision(
            channel_id="shell",
            action="dispatch_merger",
            reason="test",
            repository=self.LANE,
            pr=1,
            head_sha=HEAD_SHA,
            dispatch_ref="main",
        )

    def test_other_lane_activity_does_not_cancel(self) -> None:
        self.set_runs(
            [
                {
                    "id": 55,
                    "status": "in_progress",
                    "conclusion": None,
                    "display_title": (
                        "manual-dev-merge free-autonomy-harness/fah-docs "
                        f"docs {HEAD_SHA}"
                    ),
                }
            ]
        )
        result = mt.dispatch_merger(
            self.app, self.reader, MANAGE_REPO, self.decision()
        )
        self.assertTrue(result["dispatched"])
        self.assertEqual(len(self.app.posts), 1)
        self.assertEqual(self.app.posts[0][1]["inputs"]["lane"], self.LANE)

    def test_same_lane_activity_cancels(self) -> None:
        self.set_runs(
            [
                {
                    "id": 55,
                    "status": "in_progress",
                    "conclusion": None,
                    "display_title": f"manual-dev-merge {self.LANE} shell {HEAD_SHA}",
                }
            ]
        )
        result = mt.dispatch_merger(
            self.app, self.reader, MANAGE_REPO, self.decision()
        )
        self.assertFalse(result["dispatched"])
        self.assertTrue(result["busy"])
        self.assertEqual(self.app.posts, [])

    def active_run(
        self, run_id: int, *, channel_id: str = "shell", status: str = "in_progress"
    ) -> dict:
        return {
            "id": run_id,
            "status": status,
            "conclusion": None,
            "display_title": (
                f"manual-dev-merge {self.LANE} {channel_id} {HEAD_SHA}"
            ),
        }

    def test_one_active_run_allows_second_dispatch_at_limit_two(self) -> None:
        # Лимит 2: один active run в полосе не отменяет dispatch другого PR
        # (другого канала).
        self.set_runs([self.active_run(55, channel_id="other")])
        result = mt.dispatch_merger(
            self.app,
            self.reader,
            MANAGE_REPO,
            self.decision(),
            lane_limit=2,
        )
        self.assertTrue(result["dispatched"])
        self.assertEqual(len(self.app.posts), 1)

    def test_two_active_runs_cancel_dispatch_at_limit_two(self) -> None:
        self.set_runs([self.active_run(55), self.active_run(56)])
        result = mt.dispatch_merger(
            self.app,
            self.reader,
            MANAGE_REPO,
            self.decision(),
            lane_limit=2,
        )
        self.assertFalse(result["dispatched"])
        self.assertTrue(result["busy"])
        self.assertEqual(self.app.posts, [])

    def test_unrecognized_active_run_cancels_every_lane(self) -> None:
        self.set_runs(
            [
                {
                    "id": 55,
                    "status": "in_progress",
                    "conclusion": None,
                    "name": "manage / manual-dev-merge",
                }
            ]
        )
        result = mt.dispatch_merger(
            self.app, self.reader, MANAGE_REPO, self.decision()
        )
        self.assertFalse(result["dispatched"])
        self.assertTrue(result["busy"])
        self.assertIn("консервативно", result["reason"])
        self.assertEqual(self.app.posts, [])

    def test_truncated_runs_listing_cancels_dispatch(self) -> None:
        # Pre-POST recheck не может доказать свободу lane при обрезанном
        # списке runs -- dispatch отменяется консервативно.
        self.set_runs(completed_runs(1, 100))
        with mock.patch.object(mt, "MAX_RUN_PAGES", 1):
            result = mt.dispatch_merger(
                self.app, self.reader, MANAGE_REPO, self.decision()
            )
        self.assertFalse(result["dispatched"])
        self.assertTrue(result["busy"])
        self.assertIn("неполон", result["reason"])
        self.assertEqual(self.app.posts, [])


class DispatchPrecheckChannelTest(MergeTrainTestCase):
    """Дедуп dispatch'а по channel_id: один канал -- один active run."""

    LANE = "free-autonomy-harness/fah-shell"
    CHANNEL = "shell"

    def decision(self) -> mt.Decision:
        return mt.Decision(
            channel_id=self.CHANNEL,
            action="dispatch_merger",
            reason="test",
            repository=self.LANE,
            pr=1,
            head_sha=HEAD_SHA,
            dispatch_ref="main",
        )

    def merger_run(
        self,
        run_id: int,
        *,
        status: str = "in_progress",
        channel_id: str = CHANNEL,
    ) -> dict:
        return {
            "id": run_id,
            "status": status,
            "conclusion": None,
            "display_title": (
                f"manual-dev-merge {self.LANE} {channel_id} {HEAD_SHA}"
            ),
        }

    def dispatch(self, *, lane_limit: int = 1) -> dict:
        return mt.dispatch_merger(
            self.app,
            self.reader,
            MANAGE_REPO,
            self.decision(),
            lane_limit=lane_limit,
        )

    def test_same_channel_active_run_blocks_even_with_free_lane_capacity(
        self,
    ) -> None:
        # Lane-лимит 2 не должен разрешать второй run ТОГО ЖЕ канала: иначе
        # после успешного merge второй run падает «PR не open».
        self.set_runs([self.merger_run(55)])
        result = self.dispatch(lane_limit=2)
        self.assertFalse(result["dispatched"])
        self.assertTrue(result["busy"])
        self.assertIn(self.CHANNEL, result["reason"])
        self.assertIn("55", result["reason"])
        self.assertEqual(self.app.posts, [])

    def test_other_channel_in_same_lane_still_dispatches_at_limit_two(
        self,
    ) -> None:
        self.set_runs([self.merger_run(55, channel_id="docs")])
        result = self.dispatch(lane_limit=2)
        self.assertTrue(result["dispatched"])
        self.assertEqual(len(self.app.posts), 1)

    def test_all_active_statuses_block_same_channel(self) -> None:
        for status in ("queued", "in_progress", "pending", "waiting"):
            with self.subTest(status=status):
                self.set_runs([self.merger_run(55, status=status)])
                result = self.dispatch()
                self.assertFalse(result["dispatched"])
                self.assertTrue(result["busy"])
                self.assertEqual(self.app.posts, [])

    def test_completed_run_for_same_channel_allows_dispatch_again(self) -> None:
        self.set_runs([self.merger_run(55, status="completed")])
        result = self.dispatch()
        self.assertTrue(result["dispatched"])
        self.assertEqual(len(self.app.posts), 1)

    def test_two_consecutive_calls_dispatch_once(self) -> None:
        # После первого POST runs API уже показывает новый queued run:
        # второй вызов того же канала не диспатчит.
        runs: list[dict] = []

        def after_post() -> None:
            if not runs:
                runs.append(self.merger_run(100, status="queued"))

        self.app.post_hook = after_post
        self.set_runs(runs)
        first = self.dispatch()
        second = self.dispatch()
        self.assertTrue(first["dispatched"])
        self.assertFalse(second["dispatched"])
        self.assertTrue(second["busy"])
        self.assertEqual(len(self.app.posts), 1)


# -------------------------------------------------------- dispatch exit code
class DispatchExitCodeTest(MergeTrainTestCase):
    def two_lanes(self) -> str:
        shell = channel(
            "shell", repository="free-autonomy-harness/fah-shell", pr=1
        )
        docs = channel(
            "docs",
            repository="free-autonomy-harness/fah-docs",
            pr=2,
            head_ref="manual/docs",
        )
        self.setup_channel(shell)
        self.setup_channel(docs)
        return self.write_manifest(shell, docs)

    def test_partial_dispatch_failure_is_nonzero(self) -> None:
        # Один dispatch прошёл, другой упал: workflow не должен быть зелёным.
        manifest = self.two_lanes()
        results = [
            {
                "dispatched": True,
                "kind": "merger",
                "channel_id": "docs",
                "lane": "free-autonomy-harness/fah-docs",
            },
            {
                "dispatched": False,
                "kind": "merger",
                "channel_id": "shell",
                "reason": "lane пуст: repository канала неизвестен",
            },
        ]
        with mock.patch.object(mt, "dispatch_merger", side_effect=results):
            code, stdout, stderr = self.run_cli(
                self.base_argv(manifest) + ["--apply"]
            )
        self.assertEqual(code, 1)
        self.assertIn("dispatch FAILED shell", stderr)
        self.assertIn("lane пуст", stderr)
        plan = json.loads(stdout)
        self.assertEqual(
            [result["dispatched"] for result in plan["dispatched"]],
            [True, False],
        )

    def test_all_dispatches_successful_is_zero(self) -> None:
        manifest = self.two_lanes()
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 2)
        plan = json.loads(stdout)
        self.assertTrue(all(r["dispatched"] for r in plan["dispatched"]))


# ------------------------------------------------------------------- skips
class SkipTest(MergeTrainTestCase):
    def test_closed_or_merged_pr_is_skipped(self) -> None:
        policy = channel()
        self.setup_channel(policy, state="closed", merged=True)
        decision = self.evaluate(policy)
        self.assertFalse(decision.dispatch)
        self.assertIn("merged", decision.reason)

    def test_draft_pr_is_skipped(self) -> None:
        policy = channel()
        self.setup_channel(policy, draft=True)
        decision = self.evaluate(policy)
        self.assertFalse(decision.dispatch)
        self.assertIn("draft", decision.reason)

    def test_files_mismatch_is_skipped(self) -> None:
        policy = channel(allowed_paths=("src/app.py",))
        self.setup_channel(policy, file_names=["src/other.py"])
        decision = self.evaluate(policy)
        self.assertFalse(decision.dispatch)
        self.assertIn("path scope mismatch", decision.reason)

    def test_native_failure_is_skipped(self) -> None:
        policy = channel()
        self.setup_channel(
            policy, native_runs=[native_run(conclusion="failure")]
        )
        decision = self.evaluate(policy)
        self.assertFalse(decision.dispatch)
        self.assertIn("native checks", decision.reason)

    def test_native_missing_is_skipped(self) -> None:
        policy = channel()
        self.setup_channel(policy, native_runs=[])
        decision = self.evaluate(policy)
        self.assertFalse(decision.dispatch)
        self.assertIn("не найден", decision.reason)

    def test_cached_reject_dispatches_merger_once(self) -> None:
        # Reject не мержится, но merger -- единственный эмиттер review-fix:
        # первый тик диспатчит его ровно один раз на exact SHA.
        policy = channel()
        self.setup_channel(policy, review_runs=[review_run()])
        decision = self.evaluate(policy)
        self.assertTrue(decision.dispatch)
        self.assertTrue(decision.review_fix)
        self.assertEqual(decision.head_sha, HEAD_SHA)
        self.assertEqual(decision.retry_class, "reject")
        self.assertIn("reject", decision.reason)

    def test_unavailable_allows_one_retry_then_stops(self) -> None:
        # Cap считается по merger-попыткам (DispatchRecord), а не по
        # unavailable check run'ам: один merger run оставляет 2 check run'а.
        policy = channel()
        self.setup_channel(policy, review_runs=[unavailable_run(101)])
        self.add_run(
            910,
            HEAD_SHA,
            conclusion="failure",
            review_unavailable_run_id=101,
        )
        self.assertTrue(self.evaluate(policy, runs=self._runs_payload()).dispatch)

        self.add_run(
            911,
            HEAD_SHA,
            conclusion="failure",
            review_unavailable_run_id=102,
        )
        decision = self.evaluate(policy, runs=self._runs_payload())
        self.assertFalse(decision.dispatch)
        self.assertIn("cap", decision.reason)

    def test_unattributed_history_run_is_logged(self) -> None:
        # Run без result-artifact не связывается с expected_head_sha:
        # идемпотентность не должна молчать об этом -- warning в stderr.
        policy = channel()
        self.setup_channel(policy)
        self.set_runs(
            [
                {
                    "id": 777,
                    "status": "completed",
                    "conclusion": "failure",
                    "event": "workflow_dispatch",
                }
            ]
        )
        manifest = self.write_manifest(policy)
        code, _, stderr = self.run_cli(
            self.base_argv(manifest) + ["--dry-run"]
        )
        self.assertEqual(code, 0)
        self.assertIn("WARNING runs без result-artifact", stderr)
        self.assertIn("777", stderr)

    def test_paused_harness_is_skipped(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        manifest = self.write_manifest(policy)
        argv = self.base_argv(manifest)
        argv[argv.index("--pause-value") + 1] = "true"
        code, stdout, _ = self.run_cli(argv + ["--apply"])
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        self.assertIn("HARNESS_PAUSED=true", json.loads(stdout)["reason"])

    def test_target_repo_pause_is_skipped(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        self.reader.on_get(
            f"/repos/{policy.repository}/actions/variables/HARNESS_PAUSED",
            {"value": "true"},
        )
        decision = self.evaluate(policy)
        self.assertFalse(decision.dispatch)
        self.assertIn("HARNESS_PAUSED=true", decision.reason)

    def test_busy_merger_blocks_dispatch(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        self.set_runs([{"id": 55, "status": "in_progress", "conclusion": None}])
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(self.base_argv(manifest) + ["--apply"])
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        self.assertIn("уже active", json.loads(stdout)["reason"])

    def test_busy_run_appearing_before_post_cancels_dispatch(self) -> None:
        # Между оценкой и POST появляется merger run: pre-POST re-check обязан
        # отменить dispatch. post_hook -- tripwire: любой POST = провал теста.
        policy = channel()
        self.setup_channel(policy)
        calls = {"n": 0}

        def runs_payload(_path: str) -> dict:
            calls["n"] += 1
            # Первый полный active-свип плана: по одному GET на каждый
            # активный статус; active run появляется только к recheck.
            if calls["n"] <= len(mt.ACTIVE_STATUSES):
                return {"workflow_runs": []}
            return {
                "workflow_runs": [
                    {"id": 55, "status": "in_progress", "conclusion": None}
                ]
            }

        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/actions/workflows/"
            f"{mt.MERGER_WORKFLOW_FILE}/runs",
            runs_payload,
        )

        def forbidden_post() -> None:
            self.fail("POST не должен происходить: merger уже active")

        self.app.post_hook = forbidden_post
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(self.base_argv(manifest) + ["--apply"])
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        dispatched = json.loads(stdout)["dispatched"][0]
        self.assertFalse(dispatched["dispatched"])
        self.assertTrue(dispatched["busy"])
        self.assertIn("перед dispatch", dispatched["reason"])


# ------------------------------------------------------------ idempotency
class IdempotencyTest(MergeTrainTestCase):
    def test_existing_failed_run_for_sha_blocks_retry(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        self.add_run(900, HEAD_SHA, conclusion="failure", merged=False)
        decision = self.evaluate(policy, runs=self._runs_payload())
        self.assertFalse(decision.dispatch)
        self.assertIn("завершился failure", decision.reason)

    def test_pre_review_failure_allows_single_retry(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        self.add_run(
            904,
            HEAD_SHA,
            conclusion="failure",
            meta_review_dispatched=False,
        )
        decision = self.evaluate(policy, runs=self._runs_payload())
        self.assertTrue(decision.dispatch)
        self.assertIn("повтор после failure до meta-review", decision.reason)

    def test_pre_review_retries_are_capped(self) -> None:
        # HARNESS_MAX_PRE_REVIEW_RETRIES default 2: третья неудача -- стоп.
        policy = channel()
        self.setup_channel(policy)
        for run_id in (904, 905):
            self.add_run(
                run_id,
                HEAD_SHA,
                conclusion="failure",
                meta_review_dispatched=False,
            )
        self.assertTrue(self.evaluate(policy, runs=self._runs_payload()).dispatch)
        self.add_run(
            906,
            HEAD_SHA,
            conclusion="failure",
            meta_review_dispatched=False,
        )
        decision = self.evaluate(policy, runs=self._runs_payload())
        self.assertFalse(decision.dispatch)
        self.assertIn("завершился failure", decision.reason)

    def test_existing_merged_run_for_sha_blocks_retry(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        self.add_run(901, HEAD_SHA, conclusion="success", merged=True)
        decision = self.evaluate(policy, runs=self._runs_payload())
        self.assertFalse(decision.dispatch)
        self.assertIn("уже смержен", decision.reason)

    def test_unavailable_run_allows_single_retry(self) -> None:
        policy = channel()
        self.setup_channel(policy, review_runs=[unavailable_run(101)])
        self.add_run(902, HEAD_SHA, conclusion="failure", merged=False)
        decision = self.evaluate(policy, runs=self._runs_payload())
        self.assertTrue(decision.dispatch)
        self.assertIn("повтор после", decision.reason)

    def test_run_for_other_sha_does_not_block(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        self.add_run(903, OTHER_SHA, conclusion="failure", merged=False)
        decision = self.evaluate(policy, runs=self._runs_payload())
        self.assertTrue(decision.dispatch)


# ------------------------------------- reject: один review-fix dispatch
class RejectReviewFixDispatchTest(MergeTrainTestCase):
    """Reject не мержится, но merger диспатчится ровно один раз на SHA.

    Merger -- единственный эмиттер ``review-fix`` в fah-core; train делает
    один dispatch на (channel, pr, exact SHA), дедуп -- по истории
    DispatchRecord. Reject остаётся в отчёте (review_fix_ready), а не
    выдаётся за готовый merge.
    """

    def setup_reject(self, policy: mdm.ChannelPolicy) -> None:
        self.setup_channel(policy, review_runs=[review_run(run_id=103)])

    def test_reject_dispatches_merger_with_review_fix_flag(self) -> None:
        policy = channel()
        self.setup_reject(policy)
        decision = self.evaluate(policy)
        self.assertEqual(decision.action, "dispatch_merger")
        self.assertTrue(decision.dispatch)
        self.assertTrue(decision.review_fix)
        self.assertEqual(decision.head_sha, HEAD_SHA)
        self.assertEqual(decision.retry_class, "reject")
        self.assertIn("review-fix", decision.reason)

    def test_apply_posts_one_merger_dispatch_for_reject(self) -> None:
        policy = channel()
        self.setup_reject(policy)
        manifest = self.write_manifest(policy)
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 1)
        path, data = self.app.posts[0]
        self.assertIn("manual-dev-merge.yml/dispatches", path)
        self.assertEqual(data["inputs"]["channel_id"], policy.channel_id)
        self.assertEqual(data["inputs"]["expected_head_sha"], HEAD_SHA)
        plan = json.loads(stdout)
        # Reject не маскируется под готовый merge, но остаётся в отчёте.
        self.assertEqual(plan["ready"], [])
        self.assertEqual(plan["review_fix_ready"], [policy.channel_id])
        self.assertEqual(plan["selected"], [policy.channel_id])
        self.assertTrue(plan["decisions"][0]["review_fix"])

    def test_repeat_tick_same_sha_does_not_redispatch(self) -> None:
        policy = channel()
        self.setup_reject(policy)
        self.add_run(
            910, HEAD_SHA, conclusion="failure", review_class="reject"
        )
        decision = self.evaluate(policy, runs=self._runs_payload())
        self.assertFalse(decision.dispatch)
        self.assertIn("уже диспатчился", decision.reason)

    def test_new_sha_dispatches_again(self) -> None:
        policy = channel()
        self.setup_reject(policy)
        self.add_run(
            910, HEAD_SHA, conclusion="failure", review_class="reject"
        )
        self.setup_channel(
            policy,
            sha=OTHER_SHA,
            review_runs=[review_run(run_id=104, sha=OTHER_SHA)],
        )
        decision = self.evaluate(policy, runs=self._runs_payload())
        self.assertTrue(decision.dispatch)
        self.assertEqual(decision.head_sha, OTHER_SHA)

    def test_unavailable_and_missing_review_do_not_trigger_review_fix(
        self,
    ) -> None:
        # Не регресс: unavailable идёт прежним merger-путём (cap), а
        # отсутствие meta-review -- обычный dispatch без review-fix.
        policy = channel()
        self.setup_channel(policy, review_runs=[unavailable_run(101)])
        decision = self.evaluate(policy)
        self.assertTrue(decision.dispatch)
        self.assertFalse(decision.review_fix)

        self.setup_channel(policy, review_runs=[])
        decision = self.evaluate(policy)
        self.assertTrue(decision.dispatch)
        self.assertFalse(decision.review_fix)

    def test_reject_respects_pause(self) -> None:
        policy = channel()
        self.setup_reject(policy)
        decision = self.evaluate(policy, pause_value="true")
        self.assertFalse(decision.dispatch)
        self.assertIn("HARNESS_PAUSED", decision.reason)

    def test_reject_respects_merger_attempt_cap(self) -> None:
        policy = channel()
        self.setup_reject(policy)
        decision = self.evaluate(
            policy, retry=mt.RetryPolicy(max_merger_attempts=0)
        )
        self.assertFalse(decision.dispatch)
        self.assertIn("cap", decision.reason)

    def test_reject_dispatch_respects_lane_concurrency(self) -> None:
        policy = channel()
        self.setup_reject(policy)
        self.set_runs(
            [
                {
                    "id": 55,
                    "status": "in_progress",
                    "conclusion": None,
                    "display_title": (
                        f"manual-dev-merge {policy.repository} "
                        f"{policy.channel_id} {HEAD_SHA}"
                    ),
                }
            ]
        )
        manifest = self.write_manifest(policy)
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertIn("заняты", plan["reason"])

    def test_reject_dispatch_post_failure_is_not_success(self) -> None:
        # Сбой POST не превращается в success: exit 2, плана нет. Запись в
        # историю не появляется -- следующий тик снова диспатчит (retryable).
        policy = channel()
        self.setup_reject(policy)
        manifest = self.write_manifest(policy)

        def boom() -> None:
            raise GitHubError(502, "Bad Gateway")

        self.app.post_hook = boom
        code, stdout, _ = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.app.post_hook = None
        code, _, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 2)

    def test_reject_retryable_merger_failure_retries_within_cap(self) -> None:
        # Merger упал retryable до обработки reject: это обычный retry
        # (не review-fix), ограниченный прежним cap'ом.
        policy = channel()
        self.setup_reject(policy)
        self.add_run(
            910, HEAD_SHA, conclusion="failure", error_class="retryable"
        )
        decision = self.evaluate(policy, runs=self._runs_payload())
        self.assertTrue(decision.dispatch)
        self.assertFalse(decision.review_fix)
        self.assertEqual(decision.retry_class, "retryable")
        self.add_run(
            911, HEAD_SHA, conclusion="failure", error_class="retryable"
        )
        decision = self.evaluate(policy, runs=self._runs_payload())
        self.assertFalse(decision.dispatch)

    def test_forward_failure_retries_review_fix_once_within_cap(self) -> None:
        # Merger дошёл до reject и собрал review-fix spec, но доставка в
        # fah-core упала: это retryable, дедуп review-fix повтор не запирает.
        policy = channel()
        self.setup_reject(policy)
        self.add_run(
            910,
            HEAD_SHA,
            conclusion="failure",
            review_class="reject",
            forward_error_class="retryable",
        )
        decision = self.evaluate(policy, runs=self._runs_payload())
        self.assertTrue(decision.dispatch)
        self.assertTrue(decision.review_fix)
        self.assertEqual(decision.stage, mt.STAGE_MERGE_FAILURE)
        self.assertEqual(decision.retry_class, "retryable")
        self.assertEqual(decision.attempt, 1)
        self.assertEqual(decision.cap, 1)
        # Второй retryable-сбой доставки подряд: cap исчерпан, без цикла.
        self.add_run(
            911,
            HEAD_SHA,
            conclusion="failure",
            review_class="reject",
            forward_error_class="retryable",
        )
        decision = self.evaluate(policy, runs=self._runs_payload())
        self.assertFalse(decision.dispatch)
        self.assertIn("cap", decision.reason)

    def test_forward_failure_respects_zero_merge_failure_cap(self) -> None:
        policy = channel()
        self.setup_reject(policy)
        self.add_run(
            910,
            HEAD_SHA,
            conclusion="failure",
            review_class="reject",
            forward_error_class="retryable",
        )
        decision = self.evaluate(
            policy,
            runs=self._runs_payload(),
            retry=mt.RetryPolicy(max_merge_failure_retries=0),
        )
        self.assertFalse(decision.dispatch)
        self.assertIn("cap", decision.reason)

    def test_content_and_owner_rejects_never_retry(self) -> None:
        policy = channel()
        self.setup_reject(policy)
        for run_id, error_class in ((910, "content"), (911, "owner")):
            self.add_run(
                run_id,
                HEAD_SHA,
                conclusion="failure",
                review_class="reject",
                error_class=error_class,
            )
            decision = self.evaluate(policy, runs=self._runs_payload())
            self.assertFalse(decision.dispatch)
            self.assertIn("уже диспатчился", decision.reason)

    def test_successful_forward_after_retry_stops_repeats(self) -> None:
        policy = channel()
        self.setup_reject(policy)
        self.add_run(
            910,
            HEAD_SHA,
            conclusion="failure",
            review_class="reject",
            forward_error_class="retryable",
        )
        self.assertTrue(self.evaluate(policy, runs=self._runs_payload()).dispatch)
        # Повторный прогон доставил сигнал: reject без error_class.
        self.add_run(
            911, HEAD_SHA, conclusion="failure", review_class="reject"
        )
        decision = self.evaluate(policy, runs=self._runs_payload())
        self.assertFalse(decision.dispatch)
        self.assertIn("уже диспатчился", decision.reason)


# ------------------------------------ unavailable retry cap and recovery
class UnavailableRetryResetTest(MergeTrainTestCase):
    def test_exhausted_limit_skips_capped_channel(self) -> None:
        policy = channel()
        self.setup_channel(
            policy, review_runs=[unavailable_run(101), unavailable_run(102)]
        )
        for run_id in (910, 911):
            self.add_run(
                run_id,
                HEAD_SHA,
                conclusion="failure",
                review_unavailable_run_id=run_id - 809,
            )
        decision = self.evaluate(policy, runs=self._runs_payload())
        self.assertFalse(decision.dispatch)
        self.assertIn("cap", decision.reason)

    def test_new_head_sha_resets_counter(self) -> None:
        policy = channel()
        self.setup_channel(
            policy, review_runs=[unavailable_run(101), unavailable_run(102)]
        )
        for run_id in (910, 911):
            self.add_run(
                run_id,
                HEAD_SHA,
                conclusion="failure",
                review_unavailable_run_id=run_id - 809,
            )
        self.assertFalse(
            self.evaluate(policy, runs=self._runs_payload()).dispatch
        )
        # PR переехал на новый head: счётчик старого SHA не применяется.
        self.setup_channel(policy, sha=OTHER_SHA)
        decision = self.evaluate(policy, runs=self._runs_payload())
        self.assertTrue(decision.dispatch)
        self.assertEqual(decision.head_sha, OTHER_SHA)

    def test_recovery_success_after_unavailable_resets_counter(self) -> None:
        policy = channel()
        # Success новее двух unavailable: streak = 0, dispatch снова разрешён.
        self.setup_channel(
            policy,
            review_runs=[
                unavailable_run(101),
                unavailable_run(102),
                success_run(103),
            ],
        )
        decision = self.evaluate(policy)
        self.assertTrue(decision.dispatch)

    def test_success_between_unavailable_runs_resets_streak(self) -> None:
        policy = channel()
        # После success'а только один unavailable: лимит 2 не исчерпан.
        self.setup_channel(
            policy,
            review_runs=[
                unavailable_run(101),
                success_run(102),
                unavailable_run(103),
            ],
        )
        decision = self.evaluate(policy)
        self.assertTrue(decision.dispatch)

    def test_cached_reject_is_not_reset_by_recovery_fields(self) -> None:
        policy = channel()
        self.setup_channel(
            policy,
            review_runs=[
                unavailable_run(101),
                success_run(102),
                review_run(run_id=103),
            ],
        )
        self.add_run(
            905,
            HEAD_SHA,
            conclusion="failure",
            review_run_id=101,
            review_unavailable_run_id=101,
        )
        decision = self.evaluate(policy, runs=self._runs_payload())
        self.assertFalse(decision.dispatch)
        self.assertIn("cached meta-review reject", decision.reason)

    def test_env_override_raises_limit(self) -> None:
        policy = channel()
        self.setup_channel(
            policy, review_runs=[unavailable_run(101), unavailable_run(102)]
        )
        for run_id in (910, 911):
            self.add_run(
                run_id,
                HEAD_SHA,
                conclusion="failure",
                review_unavailable_run_id=run_id - 809,
            )
        runs = self._runs_payload()
        self.assertFalse(self.evaluate(policy, runs=runs).dispatch)
        self.assertTrue(
            self.evaluate(
                policy, runs=runs, max_unavailable_retries=3
            ).dispatch
        )

    def test_zero_limit_disables_retries(self) -> None:
        policy = channel()
        self.setup_channel(policy, review_runs=[unavailable_run(101)])
        decision = self.evaluate(policy, max_unavailable_retries=0)
        self.assertFalse(decision.dispatch)
        self.assertIn("cap", decision.reason)

    def test_cli_env_override_is_declarative(self) -> None:
        policy = channel()
        self.setup_channel(
            policy, review_runs=[unavailable_run(101), unavailable_run(102)]
        )
        manifest = self.write_manifest(policy)
        with mock.patch.dict(os.environ, {mt.UNAVAILABLE_RETRIES_ENV: "3"}):
            code, stdout, stderr = self.run_cli(
                self.base_argv(manifest) + ["--dry-run"]
            )
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["max_unavailable_retries"], 3)
        self.assertEqual(plan["ready"], [policy.channel_id])

    def test_capped_channel_does_not_reorder_others(self) -> None:
        capped = channel("aaa", pr=1)
        ready = channel("bbb", pr=2, head_ref="manual/second")
        also_capped = channel("ccc", pr=3, head_ref="manual/third")
        # Разные head SHA: check-runs маршрут у fake GitHub общий на repo+SHA,
        # иначе последний setup_channel перекрыл бы состояние первых каналов.
        self.setup_channel(
            capped,
            sha="d" * 40,
            review_runs=[
                unavailable_run(101, sha="d" * 40),
                unavailable_run(102, sha="d" * 40),
            ],
        )
        self.setup_channel(ready, sha="e" * 40)
        self.setup_channel(
            also_capped,
            sha="f" * 40,
            review_runs=[
                unavailable_run(201, sha="f" * 40),
                unavailable_run(202, sha="f" * 40),
            ],
        )
        # Две merger-попытки на каждый capped SHA: cap исчерпан по счётчику
        # DispatchRecord, а не по числу check run'ов.
        for run_id, sha in (
            (910, "d" * 40),
            (911, "d" * 40),
            (912, "f" * 40),
            (913, "f" * 40),
        ):
            self.add_run(
                run_id,
                sha,
                conclusion="failure",
                review_unavailable_run_id=run_id - 809,
            )
        manifest = self.write_manifest(capped, ready, also_capped)
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--dry-run"]
        )
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(
            [decision["channel_id"] for decision in plan["decisions"]],
            ["aaa", "bbb", "ccc"],
        )
        self.assertEqual(plan["selected"], ["bbb"])


class RecoveryProofHistoryTest(MergeTrainTestCase):
    def test_fresh_success_allows_retry_after_unavailable_failure(self) -> None:
        policy = channel()
        self.setup_channel(
            policy,
            review_runs=[
                unavailable_run(101),
                unavailable_run(102),
                success_run(103),
            ],
        )
        self.add_run(
            905,
            HEAD_SHA,
            conclusion="failure",
            review_run_id=102,
            review_unavailable_run_id=101,
        )
        decision = self.evaluate(policy, runs=self._runs_payload())
        self.assertTrue(decision.dispatch)
        self.assertIn("recovery-proof", decision.reason)

    def test_success_already_seen_by_failed_merger_is_not_proof(self) -> None:
        policy = channel()
        # Merger уже видел этот success(103) и всё равно упал: повтор того же
        # cached-состояния не разрешается, нужен новый proof или новый SHA.
        self.setup_channel(
            policy,
            review_runs=[
                unavailable_run(101),
                unavailable_run(102),
                success_run(103),
            ],
        )
        self.add_run(
            905,
            HEAD_SHA,
            conclusion="failure",
            review_run_id=103,
            review_unavailable_run_id=101,
        )
        decision = self.evaluate(policy, runs=self._runs_payload())
        self.assertFalse(decision.dispatch)
        self.assertIn("без нового SHA", decision.reason)


# --------------------------------------------------------------- event mode
class EventModeTest(MergeTrainTestCase):
    def event(self, *, workflow: str = "manage / manual-dev-merge",
              path: str = ".github/workflows/manual-dev-merge.yml",
              status: str = "completed", conclusion: str = "success",
              run_id: int = 900) -> str:
        return self.write_event(
            {
                "workflow_run": {
                    "id": run_id,
                    "name": workflow,
                    "path": path,
                    "status": status,
                    "conclusion": conclusion,
                }
            }
        )

    def test_event_mode_selects_next_ready_channel_and_excludes_trigger_sha(
        self,
    ) -> None:
        first = channel("aaa", pr=1)
        second = channel("bbb", pr=2, head_ref="manual/second")
        self.setup_channel(first)
        self.setup_channel(second, sha=OTHER_SHA)
        # Только что завершившийся merger run обработал SHA первого канала.
        self.add_run(900, HEAD_SHA, conclusion="failure", merged=False)
        manifest = self.write_manifest(first, second)
        event_path = self.event()
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest)
            + ["--event-name", "workflow_run", "--event-path", event_path]
        )
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["mode"], "apply")
        self.assertEqual(plan["exclude_head_sha"], HEAD_SHA)
        self.assertEqual(len(self.app.posts), 1)
        self.assertEqual(
            self.app.posts[0][1]["inputs"]["channel_id"], "bbb"
        )

    def test_event_from_own_workflow_is_ignored(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        manifest = self.write_manifest(policy)
        event_path = self.event(
            workflow="manage / merge-train",
            path=".github/workflows/merge-train.yml",
        )
        code, stdout, _ = self.run_cli(
            self.base_argv(manifest)
            + ["--event-name", "workflow_run", "--event-path", event_path]
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        self.assertIn("игнорируется", json.loads(stdout)["reason"])

    def test_event_from_ci_heartbeat_wakes_train_without_excluding_sha(
        self,
    ) -> None:
        # Heartbeat ci -- обычный workflow_run, но не merger: artifact
        # завершившегося run'а не читается (его нет), SHA не исключается,
        # цикл идёт в apply и диспатчит готовый канал.
        policy = channel()
        self.setup_channel(policy)
        manifest = self.write_manifest(policy)
        event_path = self.event(
            workflow=mt.CI_WORKFLOW_NAME,
            path=".github/workflows/ci.yml",
            run_id=901,
        )
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest)
            + ["--event-name", "workflow_run", "--event-path", event_path]
        )
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["mode"], "apply")
        self.assertEqual(plan["exclude_head_sha"], "")
        self.assertNotIn("WARNING", stderr)
        self.assertEqual(len(self.app.posts), 1)
        self.assertIn(
            "manual-dev-merge.yml/dispatches", self.app.posts[0][0]
        )

    def test_non_terminal_event_run_is_skipped(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        manifest = self.write_manifest(policy)
        event_path = self.event(status="in_progress", conclusion="")
        code, stdout, _ = self.run_cli(
            self.base_argv(manifest)
            + ["--event-name", "workflow_run", "--event-path", event_path]
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        self.assertIn("не terminal", json.loads(stdout)["reason"])

    def test_event_mode_defaults_to_apply_when_trigger_sha_unknown(self) -> None:
        # Artifact недоступен: SHA не исключается, но cached reject/history
        # остаются; train не падает и работает в apply. История уже несёт
        # reject-прогон merger'а -- повторного review-fix dispatch'а нет.
        policy = channel()
        self.setup_channel(policy, review_runs=[review_run()])
        self.add_run(
            905, HEAD_SHA, conclusion="failure", review_class="reject"
        )
        manifest = self.write_manifest(policy)
        event_path = self.event(run_id=999)
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest)
            + ["--event-name", "workflow_run", "--event-path", event_path]
        )
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["mode"], "apply")
        self.assertEqual(plan["exclude_head_sha"], "")
        self.assertEqual(self.app.posts, [])
        self.assertIn("WARNING", stderr)

    def test_operator_gate_mismatch_fails_closed_in_apply(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        manifest = self.write_manifest(policy)
        argv = self.base_argv(manifest)
        argv[argv.index("--dispatch-actor") + 1] = "other-bot[bot]"
        code, _, stderr = self.run_cli(argv + ["--apply"])
        self.assertEqual(code, 1)
        self.assertEqual(self.app.posts, [])
        self.assertIn("operator gate", stderr)

    def test_operator_gate_mismatch_is_only_a_warning_in_dry_run(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        manifest = self.write_manifest(policy)
        argv = self.base_argv(manifest)
        argv[argv.index("--dispatch-actor") + 1] = "other-bot[bot]"
        code, _, stderr = self.run_cli(argv + ["--dry-run"])
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        self.assertIn("WARNING", stderr)

    def test_operator_gate_allows_trusted_merger_bot(self) -> None:
        # Штатная конфигурация: HARNESS_OPERATOR = человек, dispatch делает
        # trusted merger bot (#81). Прежний gate отвергал это в apply.
        policy = channel()
        self.setup_channel(policy)
        manifest = self.write_manifest(policy)
        argv = self.base_argv(manifest)
        argv[argv.index("--merger-operator") + 1] = "beassaf01"
        argv[argv.index("--dispatch-actor") + 1] = mt.MERGER_BOT_ACTOR
        code, stdout, stderr = self.run_cli(argv + ["--apply"])
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 1)
        gate = json.loads(stdout)["operator_gate"]
        self.assertTrue(gate["compatible"])
        self.assertEqual(gate["merger_bot_actor"], mt.MERGER_BOT_ACTOR)

    def test_bot_actor_compatible_even_when_operator_is_human(self) -> None:
        # Точный кейс meta-review reject на fde89f4b: HARNESS_OPERATOR --
        # человек, а dispatch делает App free-autonomy-harness-settings, т.е.
        # actor = free-autonomy-harness-settings[bot]. Merger gate (#81)
        # пропускает bot ДО проверки оператора, поэтому train обязан считать
        # такой dispatch совместимым, а не отказываться от apply.
        self.assertTrue(
            mt.operator_gate_compatible("beassaf01", mt.MERGER_BOT_ACTOR)
        )
        # Bot-ветка не зависит от значения оператора, в т.ч. пустого.
        self.assertTrue(mt.operator_gate_compatible("", mt.MERGER_BOT_ACTOR))
        # Контроль: тот же оператор с чужим bot-актором не совместим.
        self.assertFalse(
            mt.operator_gate_compatible("beassaf01", "other-bot[bot]")
        )

    def test_operator_gate_allows_exact_operator_actor_match(self) -> None:
        self.assertTrue(
            mt.operator_gate_compatible("beassaf01", "beassaf01")
        )
        self.assertTrue(
            mt.operator_gate_compatible(
                "beassaf01", mt.MERGER_BOT_ACTOR
            )
        )
        self.assertFalse(
            mt.operator_gate_compatible("beassaf01", "other-bot[bot]")
        )

    def test_operator_gate_empty_operator_is_not_compatible(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        manifest = self.write_manifest(policy)
        argv = self.base_argv(manifest)
        argv[argv.index("--merger-operator") + 1] = ""
        code, stdout, stderr = self.run_cli(argv + ["--apply"])
        self.assertEqual(code, 1)
        self.assertEqual(self.app.posts, [])
        self.assertIn("operator gate", stderr)
        self.assertFalse(json.loads(stdout)["operator_gate"]["compatible"])

    def test_operator_gate_empty_dispatch_actor_is_not_compatible(self) -> None:
        self.assertFalse(mt.operator_gate_compatible("beassaf01", ""))
        self.assertFalse(mt.operator_gate_compatible("", ""))


# ---------------------------------------------- repository_dispatch producer
PRODUCER_PAYLOAD = {
    "repository": "free-autonomy-harness/fah-core",
    "pr": 318,
    "head_sha": HEAD_SHA,
}


class RepositoryDispatchModeTest(MergeTrainTestCase):
    """PR-W1: producer-complete -- apply; прочее -- dry_run (fail-closed).

    Payload -- только advisory координаты: train по нему не принимает
    решений, поэтому «мусорный payload» безопасно остаётся dry_run, а не
    включает dispatch.
    """

    def dispatch_event(
        self,
        action: str = "producer-complete",
        payload: object = PRODUCER_PAYLOAD,
    ) -> str:
        data: dict = {"action": action}
        if payload is not None:
            data["client_payload"] = payload
        return self.write_event(data)

    def run_dispatch(self, event_path: str, *extra: str):
        policy = channel()
        self.setup_channel(policy)
        manifest = self.write_manifest(policy)
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest)
            + [
                "--event-name",
                "repository_dispatch",
                "--event-path",
                event_path,
                *extra,
            ]
        )
        return code, stdout, stderr, policy

    def test_producer_complete_is_apply_and_continues_tick(self) -> None:
        code, stdout, stderr, policy = self.run_dispatch(self.dispatch_event())
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["mode"], "apply")
        self.assertEqual(plan["event"]["action"], "producer-complete")
        self.assertEqual(plan["event"]["producer"], PRODUCER_PAYLOAD)
        # Завершение producer'а не теряется: это не merger event, SHA не
        # исключается, тик продолжается и диспатчит готовый канал.
        self.assertEqual(plan["exclude_head_sha"], "")
        self.assertEqual(plan["ready"], [policy.channel_id])
        self.assertEqual(len(self.app.posts), 1)
        self.assertIn("manual-dev-merge.yml/dispatches", self.app.posts[0][0])

    def test_garbage_payload_stays_dry_run(self) -> None:
        invalid: list[object] = [
            None,
            {},
            [],
            "producer-complete",
            {"repository": "fah-core", "pr": 318, "head_sha": HEAD_SHA},
            {
                "repository": PRODUCER_PAYLOAD["repository"],
                "pr": "318",
                "head_sha": HEAD_SHA,
            },
            {
                "repository": PRODUCER_PAYLOAD["repository"],
                "pr": True,
                "head_sha": HEAD_SHA,
            },
            {
                "repository": PRODUCER_PAYLOAD["repository"],
                "pr": 0,
                "head_sha": HEAD_SHA,
            },
            {
                "repository": PRODUCER_PAYLOAD["repository"],
                "pr": 318,
                "head_sha": "abc",
            },
            {**PRODUCER_PAYLOAD, "run_id": "1"},
            {**PRODUCER_PAYLOAD, "workflow": ""},
        ]
        for payload in invalid:
            with self.subTest(payload=payload):
                code, stdout, stderr, _ = self.run_dispatch(
                    self.dispatch_event(payload=payload)
                )
                self.assertEqual(code, 0, stderr)
                self.assertEqual(json.loads(stdout)["mode"], "dry_run")
                self.assertEqual(self.app.posts, [])

    def test_unknown_dispatch_action_stays_dry_run(self) -> None:
        code, stdout, stderr, _ = self.run_dispatch(
            self.dispatch_event(action="some-other-event")
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["mode"], "dry_run")
        self.assertEqual(self.app.posts, [])

    def test_explicit_dry_run_wins_for_producer_complete(self) -> None:
        code, stdout, stderr, _ = self.run_dispatch(
            self.dispatch_event(), "--dry-run"
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["mode"], "dry_run")
        self.assertEqual(self.app.posts, [])

    def test_resolve_mode_classifies_only_validated_producer_complete(
        self,
    ) -> None:
        self.assertEqual(
            mt.resolve_mode(
                event_name="repository_dispatch",
                dry_run=False,
                apply=False,
                producer_complete=True,
            ),
            "apply",
        )
        self.assertEqual(
            mt.resolve_mode(
                event_name="repository_dispatch",
                dry_run=False,
                apply=False,
            ),
            "dry_run",
        )
        self.assertEqual(
            mt.resolve_mode(
                event_name="repository_dispatch",
                dry_run=True,
                apply=False,
                producer_complete=True,
            ),
            "dry_run",
        )

    def test_read_event_validates_payload(self) -> None:
        valid = mt.read_event("repository_dispatch", self.dispatch_event())
        self.assertTrue(valid.producer_complete)
        self.assertEqual(valid.producer, PRODUCER_PAYLOAD)
        garbage = mt.read_event(
            "repository_dispatch",
            self.dispatch_event(payload={"pr": 1}),
        )
        self.assertFalse(garbage.producer_complete)
        self.assertIsNone(garbage.producer)

    def test_malformed_event_json_fails_closed(self) -> None:
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        self._temp_files.append(path)
        Path(path).write_text("{not-json", encoding="utf-8")
        with self.assertRaises(mt.MergeTrainError):
            mt.read_event("repository_dispatch", path)


# ------------------------------------------------------------- dispatch ref
class DispatchRefGuardTest(MergeTrainTestCase):
    """workflow_dispatch с non-main ref не доходит до GitHub-вызовов.

    Dispatch с ветки исполняет workflow И скрипт из этого ref'а с секретами
    и App-токеном; job-guard в merge-train.yml закрывает это на уровне
    workflow, enforce_dispatch_ref -- defense in depth в скрипте.
    """

    def test_guard_allows_default_branch_dispatch(self) -> None:
        mt.enforce_dispatch_ref("workflow_dispatch", "refs/heads/main")

    def test_guard_rejects_branch_tag_and_missing_ref(self) -> None:
        for ref in (
            "refs/heads/feat/merge-train-automation",
            "refs/tags/v1",
            "",
        ):
            with self.subTest(ref=ref):
                with self.assertRaises(mt.MergeTrainError):
                    mt.enforce_dispatch_ref("workflow_dispatch", ref)

    def test_guard_is_noop_for_event_and_schedule(self) -> None:
        # workflow_run и schedule GitHub исполняет из default branch;
        # guard не должен ломать event-driven путь и cron-watchdog.
        mt.enforce_dispatch_ref("workflow_run", "refs/heads/main")
        mt.enforce_dispatch_ref("schedule", "refs/heads/main")
        mt.enforce_dispatch_ref("workflow_run", "")

    def test_branch_dispatch_fails_closed_before_any_gh_call(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        manifest = self.write_manifest(policy)
        with mock.patch.dict(
            os.environ, {"GITHUB_REF": "refs/heads/feat/merge-train-automation"}
        ):
            code, stdout, stderr = self.run_cli(
                self.base_argv(manifest)
                + ["--event-name", "workflow_dispatch", "--apply"]
            )
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("refs/heads/main", stderr)
        # Fail-closed до любого обращения к GitHub: ни чтений, ни dispatch'а.
        self.assertEqual(self.reader.gets, [])
        self.assertEqual(self.app.posts, [])

    def test_apply_without_app_token_never_uses_read_token_for_post(self) -> None:
        # Read-токен не подменяет write-токен: без APP_TOKEN apply
        # завершается fail-closed до run_train, а не dispatch'ит
        # GITHUB_TOKEN'ом (у него нет actions: write).
        with mock.patch.dict(
            os.environ, {"GH_TOKEN": "read-token", "APP_TOKEN": ""}
        ):
            with mock.patch.object(mt, "GitHub") as ctor:
                code = mt.main(["--apply"], sleep=lambda _seconds: None)
        self.assertEqual(code, 2)
        # Единственный созданный клиент -- read-клиент из GH_TOKEN.
        ctor.assert_called_once_with(token="read-token")

    def test_main_dispatch_still_plans(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        manifest = self.write_manifest(policy)
        with mock.patch.dict(os.environ, {"GITHUB_REF": "refs/heads/main"}):
            code, stdout, stderr = self.run_cli(
                self.base_argv(manifest)
                + ["--event-name", "workflow_dispatch", "--dry-run"]
            )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        self.assertEqual(json.loads(stdout)["mode"], "dry_run")

    def test_event_and_schedule_paths_ignore_ref(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        manifest = self.write_manifest(policy)
        event_path = self.write_event(
            {
                "workflow_run": {
                    "id": 900,
                    "name": "manage / manual-dev-merge",
                    "path": ".github/workflows/manual-dev-merge.yml",
                    "status": "completed",
                    "conclusion": "success",
                }
            }
        )
        branch = {"GITHUB_REF": "refs/heads/feat/merge-train-automation"}
        cases = (
            ["--event-name", "workflow_run", "--event-path", event_path],
            ["--event-name", "schedule"],
        )
        for case in cases:
            with self.subTest(event=case[1]):
                with mock.patch.dict(os.environ, branch):
                    code, stdout, stderr = self.run_cli(
                        self.base_argv(manifest) + case + ["--dry-run"]
                    )
                self.assertEqual(code, 0, stderr)
                self.assertEqual(json.loads(stdout)["mode"], "dry_run")
        self.assertEqual(self.app.posts, [])


# ---------------------------------------------------------------- producers
class ProducerTest(MergeTrainTestCase):
    def core_channel(self, channel_id: str = "core-318", pr: int = 318) -> mdm.ChannelPolicy:
        return channel(
            channel_id,
            repository="free-autonomy-harness/fah-core",
            pr=pr,
            head_ref=f"feat/core-{pr}",
        )

    def set_protection(
        self,
        repository: str,
        contexts: list[str],
        *,
        checks: list[str] | None = None,
    ) -> None:
        payload: dict = {"contexts": contexts}
        if checks is not None:
            payload["checks"] = [
                {"context": context, "app_id": 1} for context in checks
            ]
        self.reader.on_get(
            f"/repos/{repository}/branches/main/protection/required_status_checks",
            payload,
        )
        # run_cli передаёт protector как protection-клиент (administration:
        # read есть только у App); reader остаётся для прямых вызовов
        # required_status_contexts в тестах.
        self.protector.on_get(
            f"/repos/{repository}/branches/main/protection/required_status_checks",
            payload,
        )

    def set_producer_runs(
        self, repository: str, workflow: str, runs: list[dict] | None = None
    ) -> None:
        self.reader.on_get(
            f"/repos/{repository}/actions/workflows/{workflow}/runs",
            {"workflow_runs": runs or []},
        )

    def set_statuses(
        self, repository: str, sha: str, statuses: list[tuple]
    ) -> None:
        payload = []
        for item in statuses:
            context, state = item[0], item[1]
            entry: dict = {"context": context, "state": state}
            if len(item) > 2:
                entry["description"] = item[2]
            if len(item) > 3:
                entry["target_url"] = item[3]
            payload.append(entry)
        self.reader.on_get(
            f"/repos/{repository}/commits/{sha}/statuses",
            payload,
        )

    def test_missing_producer_dispatches_producer_not_merger(self) -> None:
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(
            policy.repository, ["test", "harness/verify", "external/verify"]
        )
        self.set_producer_runs(policy.repository, "verify-pr.yml")
        self.set_statuses(policy.repository, HEAD_SHA, [])
        manifest = self.write_manifest(policy)
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 1)
        path, data = self.app.posts[0]
        self.assertEqual(
            path,
            f"/repos/{policy.repository}/actions/workflows/"
            "verify-pr.yml/dispatches",
        )
        self.assertEqual(data["ref"], "main")
        self.assertEqual(
            data["inputs"], {"pr": "318", "head_sha": HEAD_SHA}
        )
        plan = json.loads(stdout)
        self.assertEqual(plan["producer_ready"], ["core-318"])
        self.assertEqual(plan["ready"], [])
        self.assertEqual(plan["dispatched"][0]["kind"], "producer")
        # Audit-лог dispatch'а producer'а (stderr), не merger'а.
        self.assertIn(
            "merge_train: dispatched producer verify-pr.yml", stderr
        )

    def test_dispatch_producer_rejects_foreign_repository(self) -> None:
        spec = mt.PRODUCERS["free-autonomy-harness/fah-verify"]
        self.assertIsNotNone(spec)
        decision = mt.Decision(
            channel_id="core-318",
            action="dispatch_producer",
            reason="test",
            # Repository канала -- fah-core, а producer spec -- из fah-verify:
            # запускать чужой workflow запрещено.
            repository="free-autonomy-harness/fah-core",
            pr=318,
            head_sha=HEAD_SHA,
            dispatch_ref="main",
            producer=mt.ProducerState(
                kind="missing", reason="test", spec=spec
            ),
        )
        with self.assertRaises(mt.MergeTrainError):
            mt.dispatch_producer(self.app, decision)
        self.assertEqual(self.app.posts, [])

    def test_pending_producer_skips_both(self) -> None:
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["harness/verify"])
        self.set_statuses(
            policy.repository, HEAD_SHA, [("harness/verify", "pending")]
        )
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertEqual(plan["decisions"][0]["producer"]["kind"], "pending")

    def test_producer_failure_skips(self) -> None:
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["harness/verify"])
        self.set_statuses(
            policy.repository, HEAD_SHA, [("harness/verify", "failure")]
        )
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertEqual(plan["decisions"][0]["producer"]["kind"], "failure")

    def test_stale_failure_before_main_push_redispatches_producer(self) -> None:
        # T133(3): producer-failure posted ДО последнего push в main
        # producer-репо = stale; ограниченный retry producer'а разрешён.
        # Даты: failure постарше коммита в main.
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["harness/verify"])
        self.set_producer_runs(policy.repository, "verify-pr.yml")
        old_ts = "2026-12-20T11:42:20Z"
        new_ts = "2026-12-24T23:15:14Z"
        self.set_statuses(
            policy.repository,
            HEAD_SHA,
            [
                (
                    "harness/verify",
                    "failure",
                    "check result invalid",
                    "https://example.test/runs/1",
                )
            ],
        )
        # Патчим даты: статус updated_at = old, main commit = new (свежее).
        for known, value in self.reader._gets:
            if known == f"/repos/{policy.repository}/commits/{HEAD_SHA}/statuses":
                value[0]["updated_at"] = old_ts
        self.reader.on_get(
            f"/repos/{policy.repository}/commits?per_page=1",
            [
                {
                    "commit": {
                        "committer": {"date": new_ts},
                    }
                }
            ],
        )
        manifest = self.write_manifest(policy)
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        decision = plan["decisions"][0]
        self.assertEqual(decision["action"], "dispatch_producer")
        self.assertIn("stale-ретрай", decision["reason"])

    def test_stale_content_class_never_redispatches(self) -> None:
        # MAJOR-fix: [content]-класс (fail-closed) не получает stale-ретрай
        # даже когда failure posted до последнего push в main.
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["harness/verify"])
        self.set_producer_runs(policy.repository, "verify-pr.yml")
        old_ts = "2026-12-20T11:42:20Z"
        new_ts = "2026-12-24T23:15:14Z"
        self.set_statuses(
            policy.repository,
            HEAD_SHA,
            [
                (
                    "harness/verify",
                    "failure",
                    "PR validation failed [content]",
                    "https://example.test/runs/1",
                )
            ],
        )
        for known, value in self.reader._gets:
            if known == f"/repos/{policy.repository}/commits/{HEAD_SHA}/statuses":
                value[0]["updated_at"] = old_ts
        self.reader.on_get(
            f"/repos/{policy.repository}/commits?per_page=1",
            [{"commit": {"committer": {"date": new_ts}}}],
        )
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        decision = plan["decisions"][0]
        self.assertEqual(decision["action"], "skip")
        self.assertEqual(decision["producer"]["kind"], "failure")

    def test_stale_owner_class_never_redispatches(self) -> None:
        # MAJOR-fix: owner-класс (invalid token) не ретраится через stale-путь.
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["harness/verify"])
        self.set_producer_runs(policy.repository, "verify-pr.yml")
        old_ts = "2026-12-20T11:42:20Z"
        new_ts = "2026-12-24T23:15:14Z"
        self.set_statuses(
            policy.repository,
            HEAD_SHA,
            [
                (
                    "harness/verify",
                    "failure",
                    "invalid token",
                    "https://example.test/runs/1",
                )
            ],
        )
        for known, value in self.reader._gets:
            if known == f"/repos/{policy.repository}/commits/{HEAD_SHA}/statuses":
                value[0]["updated_at"] = old_ts
        self.reader.on_get(
            f"/repos/{policy.repository}/commits?per_page=1",
            [{"commit": {"committer": {"date": new_ts}}}],
        )
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertEqual(plan["decisions"][0]["action"], "skip")

    def test_stale_requires_all_failing_contexts_older_than_push(self) -> None:
        # MAJOR-fix: свежий failure одного контекста блокирует stale-ретрай
        # другого (инвариант «все failing-контексты старше push»).
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(
            policy.repository, ["harness/verify", "external/verify"]
        )
        self.set_producer_runs(policy.repository, "verify-pr.yml")
        old_ts = "2026-12-20T11:42:20Z"
        new_ts = "2026-12-24T23:15:14Z"
        fresh_ts = "2026-12-26T19:50:00Z"
        self.set_statuses(
            policy.repository,
            HEAD_SHA,
            [
                (
                    "harness/verify",
                    "failure",
                    "check result invalid",
                    "https://example.test/runs/1",
                ),
                (
                    "external/verify",
                    "error",
                    "external verify failed",
                    "https://example.test/runs/2",
                ),
            ],
        )
        for known, value in self.reader._gets:
            if known == f"/repos/{policy.repository}/commits/{HEAD_SHA}/statuses":
                value[0]["updated_at"] = old_ts
                value[1]["updated_at"] = fresh_ts
        self.reader.on_get(
            f"/repos/{policy.repository}/commits?per_page=1",
            [{"commit": {"committer": {"date": new_ts}}}],
        )
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertEqual(plan["decisions"][0]["action"], "skip")

    def test_stale_all_contexts_old_redispatches_with_class_preserved(self) -> None:
        # MINOR-fix: исходный failure-класс сохраняется при stale-ретрае
        # (наблюдаемость), stale-флаг отдельный; все контексты старше push.
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(
            policy.repository, ["harness/verify", "external/verify"]
        )
        self.set_producer_runs(policy.repository, "verify-pr.yml")
        old_ts = "2026-12-20T11:42:20Z"
        new_ts = "2026-12-24T23:15:14Z"
        self.set_statuses(
            policy.repository,
            HEAD_SHA,
            [
                (
                    "harness/verify",
                    "failure",
                    "check result invalid",
                    "https://example.test/runs/1",
                ),
                (
                    "external/verify",
                    "error",
                    "external verify failed",
                    "https://example.test/runs/1",
                ),
            ],
        )
        for known, value in self.reader._gets:
            if known == f"/repos/{policy.repository}/commits/{HEAD_SHA}/statuses":
                value[0]["updated_at"] = old_ts
                value[1]["updated_at"] = old_ts
        self.reader.on_get(
            f"/repos/{policy.repository}/commits?per_page=1",
            [{"commit": {"committer": {"date": new_ts}}}],
        )
        manifest = self.write_manifest(policy)
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        decision = plan["decisions"][0]
        self.assertEqual(decision["action"], "dispatch_producer")
        self.assertIn("stale-ретрай", decision["reason"])

    def test_stale_missing_push_data_is_none_fail_closed(self) -> None:
        # None-ветвь: нет данных о последнем push = старое поведение (skip).
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["harness/verify"])
        self.set_producer_runs(policy.repository, "verify-pr.yml")
        old_ts = "2026-12-20T11:42:20Z"
        self.set_statuses(
            policy.repository,
            HEAD_SHA,
            [
                (
                    "harness/verify",
                    "failure",
                    "check result invalid",
                    "https://example.test/runs/1",
                )
            ],
        )
        for known, value in self.reader._gets:
            if known == f"/repos/{policy.repository}/commits/{HEAD_SHA}/statuses":
                value[0]["updated_at"] = old_ts
        # Пустой список коммитов main → push age None → fail-closed.
        self.reader.on_get(
            f"/repos/{policy.repository}/commits?per_page=1",
            [],
        )
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertEqual(plan["decisions"][0]["action"], "skip")

    def test_fresh_failure_after_main_push_still_skips(self) -> None:
        # Failure posted ПОСЛЕ последнего push в main тем же кодом = content,
        # повтор не оправдан: старое поведение skip.
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["harness/verify"])
        self.set_producer_runs(policy.repository, "verify-pr.yml")
        new_ts = "2026-12-24T23:15:14Z"
        newer_ts = "2026-12-26T10:00:00Z"
        self.set_statuses(
            policy.repository,
            HEAD_SHA,
            [
                (
                    "harness/verify",
                    "failure",
                    "check result invalid",
                    "https://example.test/runs/1",
                )
            ],
        )
        for known, value in self.reader._gets:
            if known == f"/repos/{policy.repository}/commits/{HEAD_SHA}/statuses":
                value[0]["updated_at"] = newer_ts
        self.reader.on_get(
            f"/repos/{policy.repository}/commits?per_page=1",
            [
                {
                    "commit": {
                        "committer": {"date": new_ts},
                    }
                }
            ],
        )
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertEqual(plan["decisions"][0]["producer"]["kind"], "failure")

    def test_structured_infra_suffix_wins_over_invalid_marker(self) -> None:
        # [infra]-суффикс авторитетнее текстового маркера 'invalid':
        # 'check result invalid [infra]' = retryable, а не owner.
        items = {
            "harness/verify": {
                "state": "failure",
                "description": "check result invalid [infra]",
            }
        }
        self.assertEqual(
            mt._producer_failure_class_markers(items), "retryable"
        )

    def test_structured_content_suffix_stays_fail_closed(self) -> None:
        items = {
            "harness/verify": {
                "state": "failure",
                "description": "PR validation failed [content]",
            }
        }
        self.assertEqual(
            mt._producer_failure_class_markers(items), "content"
        )

    def test_plain_invalid_without_suffix_is_owner(self) -> None:
        # 'invalid token' ловится суженным маркером; plain 'invalid' без
        # суффикса и без явных маркеров = unknown (Snap-путь).
        self.assertEqual(
            mt._producer_failure_class_markers(
                {"harness/verify": {"state": "failure", "description": "invalid token"}}
            ),
            "owner",
        )
        self.assertEqual(
            mt._producer_failure_class_markers(
                {"harness/verify": {"state": "failure", "description": "check result invalid"}}
            ),
            "unknown",
        )

    def test_producer_success_dispatches_merger(self) -> None:
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(
            policy.repository, ["test", "harness/verify", "external/verify"]
        )
        self.set_statuses(
            policy.repository,
            HEAD_SHA,
            [("harness/verify", "success"), ("external/verify", "success")],
        )
        manifest = self.write_manifest(policy)
        code, _, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 1)
        self.assertIn("manual-dev-merge.yml/dispatches", self.app.posts[0][0])

    def test_mapping_none_skips_with_reason(self) -> None:
        policy = channel(
            "work-1", repository="free-autonomy-harness/fah-work", pr=1
        )
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["test", "harness/verify"])
        self.set_statuses(policy.repository, HEAD_SHA, [])
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertEqual(plan["decisions"][0]["producer"]["kind"], "no_mapping")
        self.assertIn("producer", plan["decisions"][0]["reason"])
        self.assertIn(
            "неизвестен", plan["decisions"][0]["producer"]["reason"]
        )

    def test_cached_reject_blocks_producer(self) -> None:
        # Reject приоритетнее producer'а: merger диспатчится только для
        # review-fix, producer-прогон не запускается.
        policy = self.core_channel()
        self.setup_channel(policy, review_runs=[review_run()])
        self.set_protection(policy.repository, ["harness/verify"])
        self.set_statuses(policy.repository, HEAD_SHA, [])
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(self.base_argv(manifest) + ["--apply"])
        self.assertEqual(code, 0)
        self.assertEqual(len(self.app.posts), 1)
        self.assertIn("manual-dev-merge.yml/dispatches", self.app.posts[0][0])
        plan = json.loads(stdout)
        self.assertEqual(plan["producer_ready"], [])
        self.assertEqual(plan["review_fix_ready"], [policy.channel_id])

    def test_one_producer_dispatch_per_run(self) -> None:
        first = self.core_channel("core-318", pr=318)
        second = self.core_channel("core-319", pr=319)
        self.setup_channel(first)
        self.setup_channel(second)
        self.set_protection(
            "free-autonomy-harness/fah-core", ["harness/verify"]
        )
        self.set_producer_runs("free-autonomy-harness/fah-core", "verify-pr.yml")
        self.set_statuses("free-autonomy-harness/fah-core", HEAD_SHA, [])
        manifest = self.write_manifest(first, second)
        code, stdout, _ = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0)
        # Обе полосы -- один repository fah-core: за цикл не больше одного
        # dispatch в lane, поэтому второй канал только оценён, но не выбран.
        self.assertEqual(len(self.app.posts), 1)
        self.assertEqual(
            self.app.posts[0][1]["inputs"]["pr"], "318"
        )
        plan = json.loads(stdout)
        self.assertEqual(len(plan["decisions"]), 2)
        self.assertEqual(plan["selected"], ["core-318"])

    def test_active_producer_run_is_idempotent(self) -> None:
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["harness/verify"])
        self.set_statuses(policy.repository, HEAD_SHA, [])
        self.set_producer_runs(
            policy.repository,
            "verify-pr.yml",
            [
                {
                    "id": 700,
                    "status": "in_progress",
                    "conclusion": None,
                    "head_sha": HEAD_SHA,
                }
            ],
        )
        manifest = self.write_manifest(policy)
        code, _, _ = self.run_cli(self.base_argv(manifest) + ["--apply"])
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])

    def test_main_ref_producer_run_is_not_bound_to_pr(self) -> None:
        # Run producer'а на main не привязан к PR по head_sha/head_branch;
        # перед повторным dispatch статусы перечитываются и pending блокирует.
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["harness/verify"])
        calls = {"n": 0}

        def statuses(_path: str) -> list[dict]:
            calls["n"] += 1
            if calls["n"] == 1:
                return []
            return [{"context": "harness/verify", "state": "pending"}]

        self.reader.on_get(
            f"/repos/{policy.repository}/commits/{HEAD_SHA}/statuses", statuses
        )
        self.set_producer_runs(
            policy.repository,
            "verify-pr.yml",
            [
                {
                    "id": 701,
                    "status": "in_progress",
                    "conclusion": None,
                    "head_sha": BASE_SHA,
                    "head_branch": "main",
                }
            ],
        )
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(self.base_argv(manifest) + ["--apply"])
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        producer = json.loads(stdout)["decisions"][0]["producer"]
        self.assertEqual(producer["kind"], "pending")
        self.assertIn("recheck", producer["reason"])

    def test_unknown_branch_protection_without_mapping_skips(self) -> None:
        # Без protection-клиента (нет PROTECTION_TOKEN) GITHUB_TOKEN получает
        # 403: required statuses неизвестны, mapping отсутствует -- прежний
        # честный fail-closed skip, а не выдуманный producer.
        policy = channel(
            "work-1", repository="free-autonomy-harness/fah-work", pr=1
        )
        self.setup_channel(policy)

        def forbidden(path: str):
            raise GitHubError(403, "Forbidden", path)

        self.reader.on_get(
            f"/repos/{policy.repository}/branches/main/"
            "protection/required_status_checks",
            forbidden,
        )
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(
            self.base_argv(manifest) + ["--apply"], protection=False
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        decision = json.loads(stdout)["decisions"][0]
        self.assertEqual(decision["producer"]["kind"], "no_mapping")
        self.assertIn("branch protection", decision["producer"]["reason"])

    def test_protection_client_403_without_mapping_still_skips(self) -> None:
        # Даже с protection-клиентом 403 (например App не имеет
        # administration) не выдумывает статусы: mapping отсутствует --
        # fail-closed skip.
        policy = channel(
            "work-1", repository="free-autonomy-harness/fah-work", pr=1
        )
        self.setup_channel(policy)

        def forbidden(path: str):
            raise GitHubError(403, "Forbidden", path)

        self.protector.on_get(
            f"/repos/{policy.repository}/branches/main/"
            "protection/required_status_checks",
            forbidden,
        )
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(self.base_argv(manifest) + ["--apply"])
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        decision = json.loads(stdout)["decisions"][0]
        self.assertEqual(decision["producer"]["kind"], "no_mapping")

    def test_protection_via_app_reads_live_statuses_and_dispatches_merger(self) -> None:
        # Реальный кейс владельца: fah-work в branch protection требует только
        # native 'test' (producer-статусов нет). GITHUB_TOKEN получает 403,
        # protection-клиент читает live protection -- канал готов, merger
        # диспатчится. Раньше здесь был skip «mapping отсутствует».
        policy = channel(
            "work-28",
            repository="free-autonomy-harness/fah-work",
            pr=28,
            native_checks=("test",),
        )
        self.setup_channel(policy)

        def forbidden(path: str):
            raise GitHubError(403, "Forbidden", path)

        self.reader.on_get(
            f"/repos/{policy.repository}/branches/main/"
            "protection/required_status_checks",
            forbidden,
        )
        # Только protection-клиент видит live protection; reader остаётся 403.
        # Если код вернётся к reader'у, тест снова станет skip'ом и упадёт.
        self.protector.on_get(
            f"/repos/{policy.repository}/branches/main/"
            "protection/required_status_checks",
            {"contexts": ["test"]},
        )
        manifest = self.write_manifest(policy)
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 1)
        self.assertIn("manual-dev-merge.yml/dispatches", self.app.posts[0][0])
        plan = json.loads(stdout)
        self.assertEqual(plan["ready"], ["work-28"])
        self.assertEqual(
            plan["decisions"][0]["producer"]["reason"],
            "required producer-statuses нет (branch protection)",
        )

    def test_protection_via_app_404_is_unprotected_branch(self) -> None:
        # 404 от protection-клиента = ветка без protection (как
        # fah-manage-settings main): required statuses нет, merger
        # диспатчится, а не скипается.
        policy = channel(
            "manage-75",
            repository="free-autonomy-harness/fah-manage-settings",
            pr=75,
            head_ref="feat/channel-gen-pr2",
        )
        self.setup_channel(policy)

        def not_protected(path: str):
            raise GitHubError(404, "Branch not protected", path)

        def forbidden(path: str):
            raise GitHubError(403, "Forbidden", path)

        self.reader.on_get(
            f"/repos/{policy.repository}/branches/main/"
            "protection/required_status_checks",
            forbidden,
        )
        self.protector.on_get(
            f"/repos/{policy.repository}/branches/main/"
            "protection/required_status_checks",
            not_protected,
        )
        manifest = self.write_manifest(policy)
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 1)
        self.assertIn("manual-dev-merge.yml/dispatches", self.app.posts[0][0])
        plan = json.loads(stdout)
        self.assertEqual(plan["ready"], ["manage-75"])

    def test_protection_token_env_builds_separate_read_client(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"PROTECTION_TOKEN": "protection-token"},
        ):
            with mock.patch.object(mt, "GitHub") as ctor:
                client = mt.protection_client()
        ctor.assert_called_once_with(token="protection-token")
        self.assertIs(client, ctor.return_value)

    def test_no_protection_token_env_returns_none(self) -> None:
        with mock.patch.dict(os.environ, {"PROTECTION_TOKEN": ""}):
            self.assertIsNone(mt.protection_client())

    def test_unknown_status_state_blocks(self) -> None:
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["harness/verify"])
        self.set_statuses(policy.repository, HEAD_SHA, [("harness/verify", "")])
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(self.base_argv(manifest) + ["--apply"])
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        producer = json.loads(stdout)["decisions"][0]["producer"]
        self.assertEqual(producer["kind"], "pending")
        self.assertIn("unknown", producer["reason"])

    def test_producer_runs_api_error_is_fail_closed(self) -> None:
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["harness/verify"])
        self.set_statuses(policy.repository, HEAD_SHA, [])

        def broken(path: str):
            raise GitHubError(500, "Server Error", path)

        self.reader.on_get(
            f"/repos/{policy.repository}/actions/workflows/verify-pr.yml/runs",
            broken,
        )
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(self.base_argv(manifest) + ["--apply"])
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        producer = json.loads(stdout)["decisions"][0]["producer"]
        self.assertEqual(producer["kind"], "unknown")
        self.assertIn("producer runs", producer["reason"])

    def test_required_contexts_include_checks_field(self) -> None:
        policy = self.core_channel()
        self.set_protection(
            policy.repository, [], checks=["harness/verify", "test"]
        )
        contexts = mt.required_status_contexts(self.reader, policy, {})
        self.assertEqual(contexts, ("harness/verify", "test"))

    def test_fah_verify_mapping_is_honest(self) -> None:
        spec = mt.PRODUCERS["free-autonomy-harness/fah-verify"]
        self.assertIsNotNone(spec)
        self.assertEqual(spec.workflow, "verify.yml")
        self.assertEqual(spec.produced_statuses, ("external/verify",))
        self.assertEqual(
            spec.inputs(19, HEAD_SHA),
            {
                "mode": "ref",
                "target": "core",
                "target_repo": "free-autonomy-harness/fah-verify",
                "head_sha": HEAD_SHA,
            },
        )

    def test_core_mapping_inputs(self) -> None:
        spec = mt.PRODUCERS["free-autonomy-harness/fah-core"]
        self.assertIsNotNone(spec)
        self.assertEqual(spec.workflow, "verify-pr.yml")
        self.assertEqual(
            spec.inputs(318, HEAD_SHA), {"pr": "318", "head_sha": HEAD_SHA}
        )

    def test_producers_are_only_trusted_verify_workflows(self) -> None:
        # Единственная дополнительная мутация train'а -- dispatch producer'а;
        # маппинг обязан указывать только trusted verify-workflow'ы (никаких
        # merge- или admin-workflow'ов в других репозиториях).
        allowed = {"verify-pr.yml", "verify.yml"}
        self.assertTrue(mt.PRODUCERS)
        for repo, spec in mt.PRODUCERS.items():
            if spec is None:
                continue
            self.assertIn(spec.workflow, allowed, msg=repo)
            self.assertTrue(spec.produced_statuses, msg=repo)
            self.assertTrue(
                all(
                    status in ("harness/verify", "external/verify")
                    for status in spec.produced_statuses
                ),
                msg=repo,
            )

    # ------------------------------------------------ producer retry (PR-M1)
    def test_producer_infra_failure_allows_one_retry(self) -> None:
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["harness/verify"])
        self.set_statuses(
            policy.repository,
            HEAD_SHA,
            [("harness/verify", "failure", "[infra] dispatch failed")],
        )
        manifest = self.write_manifest(policy)
        code, _, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 1)
        self.assertIn("verify-pr.yml/dispatches", self.app.posts[0][0])
        self.assertIn("stage=producer", stderr)
        self.assertIn("class=retryable action=dispatch", stderr)

    def test_producer_owner_failure_is_not_retried(self) -> None:
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["harness/verify"])
        self.set_statuses(
            policy.repository,
            HEAD_SHA,
            [("harness/verify", "failure", "[owner] missing permission")],
        )
        manifest = self.write_manifest(policy)
        code, _, _ = self.run_cli(self.base_argv(manifest) + ["--apply"])
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])

    def test_producer_attempts_cap_blocks_retry(self) -> None:
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["harness/verify"])
        self.set_statuses(
            policy.repository,
            HEAD_SHA,
            [
                ("harness/verify", "failure", "[infra] first"),
                ("harness/verify", "failure", "[infra] second"),
            ],
        )
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        decision = json.loads(stdout)["decisions"][0]
        self.assertIn("producer-attempt cap", decision["reason"])

    def test_producer_attempts_exhausted_same_head_is_deferred_not_terminal(
        self,
    ) -> None:
        # Исчерпанный на одном head бюджет попыток -- non-terminal deferred:
        # не dispatch сейчас, но и не вечная смерть задачи.
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["harness/verify"])
        self.set_statuses(
            policy.repository,
            HEAD_SHA,
            [
                ("harness/verify", "failure", "[infra] first"),
                ("harness/verify", "failure", "[infra] second"),
            ],
        )
        decision = self.evaluate(policy, retry=mt.RetryPolicy(max_producer_attempts=2))
        self.assertEqual(decision.action, "skip")
        self.assertFalse(decision.terminal)
        self.assertIn("deferred (non-terminal)", decision.reason)
        self.assertEqual(decision.stage, "producer")
        self.assertEqual(decision.attempt, 2)
        self.assertEqual(decision.cap, 2)
        self.assertGreater(decision.backoff, 0.0)

    def test_producer_attempts_cooldown_redispatches_same_head(self) -> None:
        # Тот же head SHA: внутри cooldown'а dispatch'а нет (анти-loop для
        # одного и того же head сохранён), после cooldown'а попытка снова
        # разрешена. Даты попыток старше окна cooldown'а.
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["harness/verify"])
        self.set_producer_runs(policy.repository, "verify-pr.yml")
        old_ts = "2020-01-01T00:00:00Z"
        self.set_statuses(
            policy.repository,
            HEAD_SHA,
            [
                ("harness/verify", "failure", "[infra] first", "https://example.test/run/2"),
                ("harness/verify", "failure", "[infra] second", "https://example.test/run/1"),
            ],
        )
        for known, value in self.reader._gets:
            if known == f"/repos/{policy.repository}/commits/{HEAD_SHA}/statuses":
                value[0]["updated_at"] = old_ts
                value[1]["updated_at"] = old_ts
        manifest = self.write_manifest(policy)
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 1)
        self.assertIn("verify-pr.yml/dispatches", self.app.posts[0][0])
        decision = json.loads(stdout)["decisions"][0]
        self.assertEqual(decision["action"], "dispatch_producer")
        self.assertIn("stage=producer attempt=0 cap=2 class=retryable action=dispatch", stderr)

    def test_producer_attempts_within_cooldown_still_stops_same_head(self) -> None:
        # Анти-loop: свежие попытки на том же head (в окне cooldown'а) не
        # дают повторного dispatch'а, даже если они уже исчерпали cap.
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["harness/verify"])
        self.set_statuses(
            policy.repository,
            HEAD_SHA,
            [
                ("harness/verify", "failure", "[infra] first", "https://example.test/run/2"),
                ("harness/verify", "failure", "[infra] second", "https://example.test/run/1"),
            ],
        )
        for known, value in self.reader._gets:
            if known == f"/repos/{policy.repository}/commits/{HEAD_SHA}/statuses":
                value[0]["updated_at"] = "2099-01-01T00:00:00Z"
                value[1]["updated_at"] = "2099-01-01T00:00:00Z"
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        decision = json.loads(stdout)["decisions"][0]
        self.assertEqual(decision["action"], "skip")
        self.assertIn("producer-attempt cap", decision["reason"])
        self.assertIn("deferred (non-terminal)", decision["reason"])

    def test_producer_new_head_gets_fresh_budget(self) -> None:
        # Новый head SHA (push/пересборка ветки) получает свежий бюджет
        # попыток: исчерпание на старом head не блокирует новый.
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["harness/verify"])
        self.set_statuses(
            policy.repository,
            HEAD_SHA,
            [
                ("harness/verify", "failure", "[infra] first"),
                ("harness/verify", "failure", "[infra] second"),
            ],
        )
        old_decision = self.evaluate(policy, retry=mt.RetryPolicy(max_producer_attempts=2))
        self.assertEqual(old_decision.action, "skip")
        self.assertIn("deferred (non-terminal)", old_decision.reason)
        # PR уехал на новый head: статусов на нём нет -- старый бюджет не
        # переносится.
        self.setup_channel(policy, sha=OTHER_SHA)
        self.set_producer_runs(policy.repository, "verify-pr.yml")
        self.set_statuses(policy.repository, OTHER_SHA, [])
        new_decision = self.evaluate(policy, retry=mt.RetryPolicy(max_producer_attempts=2))
        self.assertEqual(new_decision.action, "dispatch_producer")
        self.assertEqual(new_decision.head_sha, OTHER_SHA)
        self.assertEqual(new_decision.attempt, 0)
        self.assertEqual(new_decision.cap, 2)

    def test_producer_attempts_cooldown_garbage_falls_back_to_default(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            policy = mt.retry_policy(
                {
                    mt.PRODUCER_ATTEMPTS_ENV: "garbage",
                    mt.PRODUCER_ATTEMPTS_COOLDOWN_ENV: "garbage",
                },
                config_path="/nonexistent/fah.config.yml",
            )
        self.assertEqual(policy, mt.RetryPolicy())
        self.assertEqual(policy.max_producer_attempts, 2)
        self.assertEqual(policy.producer_attempts_cooldown_minutes, 60.0)
        self.assertIn("WARNING", stderr.getvalue())
        for raw in ("0", "-5", "nan", "inf"):
            with self.subTest(raw=raw):
                with redirect_stderr(io.StringIO()):
                    bad = mt.retry_policy(
                        {mt.PRODUCER_ATTEMPTS_COOLDOWN_ENV: raw},
                        config_path="/nonexistent/fah.config.yml",
                    )
                self.assertEqual(
                    bad.producer_attempts_cooldown_minutes,
                    mt.DEFAULT_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES,
                )

    def test_stale_pending_producer_run_allows_retry_after_ttl(self) -> None:
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["harness/verify"])
        self.set_statuses(
            policy.repository, HEAD_SHA, [("harness/verify", "pending")]
        )
        self.set_producer_runs(
            policy.repository,
            "verify-pr.yml",
            [
                {
                    "id": 700,
                    "status": "in_progress",
                    "conclusion": None,
                    "head_sha": HEAD_SHA,
                    "created_at": "2020-01-01T00:00:00Z",
                }
            ],
        )
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(self.app.posts), 1)
        self.assertIn("verify-pr.yml/dispatches", self.app.posts[0][0])
        producer = json.loads(stdout)["decisions"][0]["producer"]
        self.assertEqual(producer["kind"], "stale_pending")

    def test_fresh_pending_producer_run_blocks_dispatch(self) -> None:
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["harness/verify"])
        self.set_statuses(
            policy.repository, HEAD_SHA, [("harness/verify", "pending")]
        )
        # created_at отсутствует -> возраст неизвестен -> консервативно свежий.
        self.set_producer_runs(
            policy.repository,
            "verify-pr.yml",
            [
                {
                    "id": 701,
                    "status": "in_progress",
                    "conclusion": None,
                    "head_sha": HEAD_SHA,
                }
            ],
        )
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        producer = json.loads(stdout)["decisions"][0]["producer"]
        self.assertEqual(producer["kind"], "pending")


# -------------------------------------- Snap classification of producer failures
class ProducerSnapClassificationTest(MergeTrainTestCase):
    """Snap -- вход в класс producer-сбоя; маркеры и гейты остаются в коде.

    Контракт:
    * firm-маркеры (owner/retryable) авторитетны -- Snap не спрашивается и
      не может сделать owner retryable;
    * Snap спрашивается только при неоднозначном тексте (unknown);
    * доступный Snap может уточнить класс, но cap'ы остаются в retry-политике:
      retryable не обходит лимит попыток, а reject не становится merge;
    * недоступность/ошибка/мусор -- прежний fail-closed fallback (unknown);
    * значения env-секретов не попадают ни в Snap-state, ни в audit/stderr.
    """

    def core_channel(
        self, channel_id: str = "core-318", pr: int = 318
    ) -> mdm.ChannelPolicy:
        return channel(
            channel_id,
            repository="free-autonomy-harness/fah-core",
            pr=pr,
            head_ref=f"feat/core-{pr}",
        )

    def set_protection(self, repository: str, contexts: list[str]) -> None:
        payload: dict = {"contexts": contexts}
        self.reader.on_get(
            f"/repos/{repository}/branches/main/protection/required_status_checks",
            payload,
        )
        self.protector.on_get(
            f"/repos/{repository}/branches/main/protection/required_status_checks",
            payload,
        )

    def set_statuses(
        self, repository: str, sha: str, statuses: list[tuple]
    ) -> None:
        payload = []
        for item in statuses:
            context, state = item[0], item[1]
            entry: dict = {"context": context, "state": state}
            if len(item) > 2:
                entry["description"] = item[2]
            if len(item) > 3:
                entry["target_url"] = item[3]
            payload.append(entry)
        self.reader.on_get(
            f"/repos/{repository}/commits/{sha}/statuses", payload
        )

    @staticmethod
    def items(
        description: str = "", state: str = "failure"
    ) -> dict[str, dict]:
        return {
            "harness/verify": {
                "context": "harness/verify",
                "state": state,
                "description": description,
            }
        }

    @staticmethod
    def answer(choice: str, confidence: float = 0.9) -> dict:
        return {
            "producer_failure_class": {
                "type": "choice",
                "choice": choice,
                "probabilities": {choice: 1.0},
                "confidence": confidence,
            }
        }

    def classify(self, items, decide, audit=None) -> str:
        return mt.producer_failure_class(
            items, decide_fn=decide, audit=audit
        )

    # ------------------------------------------------------------- unit-level
    def test_firm_markers_are_never_overridden_by_snap(self) -> None:
        calls: list = []

        def decide(state, questions):
            calls.append(state)
            return self.answer("retryable", 0.99)

        self.assertEqual(
            self.classify(self.items("permission denied"), decide), "owner"
        )
        self.assertEqual(
            self.classify(self.items("upstream timeout"), decide), "retryable"
        )
        # Firm-класс -- не выбор: Snap даже не спрашивали.
        self.assertEqual(calls, [])

    def test_snap_retryable_resolves_ambiguous_class(self) -> None:
        audit: dict = {}
        seen: list = []

        def decide(state, questions):
            seen.append((state, questions))
            return self.answer("retryable", 0.8)

        stderr = io.StringIO()
        with mock.patch.object(
            mt, "_snap_model_name", return_value="cfg-snap"
        ), redirect_stderr(stderr):
            result = self.classify(
                self.items("workflow crashed"), decide, audit
            )
        self.assertEqual(result, "retryable")
        self.assertTrue(audit["used"])
        self.assertEqual(audit["class"], "retryable")
        # Имя модели -- из models.snap конфига, не хардкод в коде.
        self.assertEqual(audit["model"], "cfg-snap")
        self.assertAlmostEqual(audit["confidence"], 0.8)
        state, questions = seen[0]
        # Snap видит только маскированный текст статуса, без target_url.
        self.assertEqual(set(state), {"status_text"})
        self.assertIn(
            "harness/verify failure workflow crashed", state["status_text"]
        )
        self.assertEqual(questions[0]["type"], "choice")
        self.assertEqual(
            questions[0]["criteria"], list(mt.PRODUCER_SNAP_CLASSES)
        )
        # Явный лог: модель, класс, confidence; без секретов.
        line = stderr.getvalue()
        self.assertIn("model=cfg-snap", line)
        self.assertIn("class=retryable", line)
        self.assertIn("confidence=0.80", line)

    def test_snap_owner_resolves_ambiguous_class(self) -> None:
        audit: dict = {}
        with redirect_stderr(io.StringIO()):
            result = self.classify(
                self.items("workflow crashed"),
                lambda state, questions: self.answer("owner", 0.7),
                audit,
            )
        self.assertEqual(result, "owner")
        self.assertTrue(audit["used"])
        self.assertEqual(audit["class"], "owner")

    def test_snap_unknown_keeps_fail_closed_unknown(self) -> None:
        audit: dict = {}
        with redirect_stderr(io.StringIO()):
            result = self.classify(
                self.items("workflow crashed"),
                lambda state, questions: self.answer("unknown", 0.9),
                audit,
            )
        self.assertEqual(result, "unknown")

    def test_garbage_answers_fall_back_fail_closed(self) -> None:
        garbage = [
            None,
            [],
            "retryable",
            {},
            {"producer_failure_class": None},
            {"producer_failure_class": {"type": "choice", "confidence": 0.9}},
            {"producer_failure_class": {"type": "score", "choice": "retryable", "confidence": 0.9}},
            {"producer_failure_class": {"type": "choice", "choice": "merge", "confidence": 0.9}},
            {"producer_failure_class": {"type": "choice", "choice": "retryable", "confidence": "0.9"}},
            {"producer_failure_class": {"type": "choice", "choice": "retryable", "confidence": True}},
            {"producer_failure_class": {"type": "choice", "choice": "retryable", "confidence": 0.1}},
            {"producer_failure_class": {"type": "choice", "choice": "retryable", "confidence": float("nan")}},
            {"producer_failure_class": {"type": "choice", "choice": "retryable", "confidence": -0.1}},
        ]
        for value in garbage:
            with self.subTest(answer=value):
                audit: dict = {}
                with redirect_stderr(io.StringIO()):
                    result = self.classify(
                        self.items("workflow crashed"),
                        lambda state, questions, answer=value: answer,
                        audit,
                    )
                self.assertEqual(result, "unknown")
                self.assertFalse(audit["used"])
                self.assertTrue(audit["reason"])

    def test_snap_error_falls_back(self) -> None:
        audit: dict = {}

        def decide(state, questions):
            raise RuntimeError("snap down")

        with redirect_stderr(io.StringIO()):
            result = self.classify(
                self.items("workflow crashed"), decide, audit
            )
        self.assertEqual(result, "unknown")
        self.assertFalse(audit["used"])
        self.assertIn("RuntimeError", audit["reason"])

    def test_unavailable_client_falls_back(self) -> None:
        audit: dict = {}
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            # _default_decide в тестах подменён на None (MergeTrainTestCase).
            result = self.classify(self.items("workflow crashed"), None, audit)
        self.assertEqual(result, "unknown")
        self.assertFalse(audit["used"])
        self.assertIn("недоступен", audit["reason"])
        self.assertIn("degraded", stderr.getvalue())

    def test_kill_switch_skips_snap(self) -> None:
        audit: dict = {}

        def decide(state, questions):
            raise AssertionError("Snap must not be called")

        with mock.patch.dict(
            os.environ, {mt.snap_priority.KILL_SWITCH_ENV: "0"}
        ), redirect_stderr(io.StringIO()):
            result = self.classify(
                self.items("workflow crashed"), decide, audit
            )
        self.assertEqual(result, "unknown")
        self.assertFalse(audit["used"])
        self.assertIn("kill-switch", audit["reason"])

    def test_secret_values_never_logged(self) -> None:
        marker = "snap-secret-marker-value"
        seen: dict = {}

        def decide(state, questions):
            seen.update(state)
            raise RuntimeError(f"upstream rejected {marker}")

        audit: dict = {}
        stderr = io.StringIO()
        with mock.patch.dict(
            os.environ, {"SUBQ_API_KEY": marker}
        ), redirect_stderr(stderr):
            result = self.classify(
                self.items(f"workflow crashed {marker}"), decide, audit
            )
        self.assertEqual(result, "unknown")
        # Ни state, уходящий в Snap, ни audit, ни stderr не несут значения.
        self.assertNotIn(marker, json.dumps(seen))
        self.assertNotIn(marker, json.dumps(audit))
        self.assertNotIn(marker, stderr.getvalue())
        self.assertIn("***", audit["reason"])

    def test_model_name_reads_models_snap_config(self) -> None:
        fake = types.SimpleNamespace(
            resolve_config=lambda: {"model": "snap-from-config"}
        )
        with mock.patch.dict(sys.modules, {"decision_model": fake}):
            self.assertEqual(mt._snap_model_name(), "snap-from-config")

    def test_model_name_empty_when_config_unreadable(self) -> None:
        def boom():
            raise RuntimeError("no config")

        fake = types.SimpleNamespace(resolve_config=boom)
        with mock.patch.dict(sys.modules, {"decision_model": fake}):
            self.assertEqual(mt._snap_model_name(), "")

    # ------------------------------------------------------- end-to-end train
    def test_ambiguous_failure_with_snap_retryable_dispatches_producer(
        self,
    ) -> None:
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["harness/verify"])
        self.set_statuses(
            policy.repository,
            HEAD_SHA,
            [("harness/verify", "failure", "workflow crashed")],
        )
        manifest = self.write_manifest(policy)
        decide = lambda state, questions: self.answer("retryable", 0.9)  # noqa: E731
        with mock.patch.object(
            mt, "_default_decide", return_value=decide
        ), mock.patch.object(
            mt, "_snap_model_name", return_value="cfg-snap"
        ):
            code, stdout, stderr = self.run_cli(
                self.base_argv(manifest) + ["--apply"]
            )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 1)
        self.assertIn("verify-pr.yml/dispatches", self.app.posts[0][0])
        producer = json.loads(stdout)["decisions"][0]["producer"]
        self.assertEqual(producer["kind"], "failure_retryable")
        self.assertTrue(producer["snap"]["used"])
        self.assertEqual(producer["snap"]["class"], "retryable")
        self.assertEqual(producer["snap"]["model"], "cfg-snap")

    def test_ambiguous_failure_without_snap_keeps_failure_skip(self) -> None:
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["harness/verify"])
        self.set_statuses(
            policy.repository,
            HEAD_SHA,
            [("harness/verify", "failure", "workflow crashed")],
        )
        manifest = self.write_manifest(policy)
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        producer = json.loads(stdout)["decisions"][0]["producer"]
        self.assertEqual(producer["kind"], "failure")
        self.assertFalse(producer["snap"]["used"])
        self.assertIn("degraded", stderr)

    def test_owner_markers_cannot_be_flipped_to_retry(self) -> None:
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["harness/verify"])
        self.set_statuses(
            policy.repository,
            HEAD_SHA,
            [("harness/verify", "failure", "permission denied")],
        )
        manifest = self.write_manifest(policy)

        def decide(state, questions):
            raise AssertionError("Snap must not be asked for owner markers")

        with mock.patch.object(mt, "_default_decide", return_value=decide):
            code, stdout, stderr = self.run_cli(
                self.base_argv(manifest) + ["--apply"]
            )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        producer = json.loads(stdout)["decisions"][0]["producer"]
        self.assertEqual(producer["kind"], "failure")
        self.assertFalse(producer["snap"]["used"])
        self.assertIn("firm-класс", producer["snap"]["reason"])

    def test_snap_retryable_respects_producer_attempt_cap(self) -> None:
        policy = self.core_channel()
        self.setup_channel(policy)
        self.set_protection(policy.repository, ["harness/verify"])
        # Две попытки producer'а (distinct target_url) = cap исчерпан.
        self.set_statuses(
            policy.repository,
            HEAD_SHA,
            [
                ("harness/verify", "failure", "workflow crashed", "https://example.test/run/2"),
                ("harness/verify", "failure", "workflow crashed", "https://example.test/run/1"),
            ],
        )
        manifest = self.write_manifest(policy)
        decide = lambda state, questions: self.answer("retryable", 0.9)  # noqa: E731
        with mock.patch.object(mt, "_default_decide", return_value=decide):
            code, stdout, stderr = self.run_cli(
                self.base_argv(manifest) + ["--apply"]
            )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        decision = json.loads(stdout)["decisions"][0]
        self.assertEqual(decision["producer"]["kind"], "failure_retryable")
        self.assertIn("cap", decision["reason"])

    def test_cached_reject_never_becomes_merge_or_producer_retry(self) -> None:
        policy = self.core_channel()
        self.setup_channel(policy, review_runs=[review_run()])
        self.set_statuses(policy.repository, HEAD_SHA, [])
        manifest = self.write_manifest(policy)

        def decide(state, questions):
            raise AssertionError("reject path must not consult producer Snap")

        with mock.patch.object(mt, "_default_decide", return_value=decide):
            code, stdout, stderr = self.run_cli(
                self.base_argv(manifest) + ["--apply"]
            )
        self.assertEqual(code, 0, stderr)
        # Единственный dispatch -- review-fix merger'а, не merge и не producer.
        self.assertEqual(len(self.app.posts), 1)
        self.assertIn("manual-dev-merge.yml/dispatches", self.app.posts[0][0])
        plan = json.loads(stdout)
        self.assertEqual(plan["ready"], [])
        self.assertEqual(plan["producer_ready"], [])
        self.assertEqual(plan["review_fix_ready"], [policy.channel_id])


# --------------------------------------------------- raw artifact download
class RawArtifactDownloadTest(unittest.TestCase):
    URL = (
        "https://api.github.com/repos/free-autonomy-harness/fah-manage-settings"
        "/actions/artifacts/1/zip"
    )
    STORAGE = "https://objects.githubusercontent.com/signed/artifact.zip"

    class _Response(io.BytesIO):
        def __enter__(self):  # noqa: ANN001
            return self

        def __exit__(self, *exc):  # noqa: ANN002
            return False

    def raw_gh(self) -> types.SimpleNamespace:
        # Без download-хука: используется raw-HTTP ветка.
        return types.SimpleNamespace(token="secret-token")

    def test_redirect_downloads_from_storage_without_authorization(self) -> None:
        captured: list[urllib.request.Request] = []

        def fake_urlopen(request, timeout=0):  # noqa: ANN001
            captured.append(request)
            return self._Response(b"zip-data")

        opener = mock.Mock()
        opener.open.side_effect = urllib.error.HTTPError(
            self.URL, 302, "Found", {"Location": self.STORAGE}, None
        )
        with mock.patch.object(
            mt.urllib.request, "build_opener", return_value=opener
        ), mock.patch.object(
            mt.urllib.request, "urlopen", side_effect=fake_urlopen
        ):
            data = mt._download_artifact_bytes(self.raw_gh(), self.URL)
        self.assertEqual(data, b"zip-data")
        initial = opener.open.call_args[0][0]
        self.assertEqual(
            initial.get_header("Authorization"), "Bearer secret-token"
        )
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0].full_url, self.STORAGE)
        self.assertIsNone(captured[0].get_header("Authorization"))

    def test_redirect_without_location_is_refused(self) -> None:
        opener = mock.Mock()
        opener.open.side_effect = urllib.error.HTTPError(
            self.URL, 302, "Found", {}, None
        )
        with mock.patch.object(
            mt.urllib.request, "build_opener", return_value=opener
        ):
            with self.assertRaises(urllib.error.HTTPError):
                mt._download_artifact_bytes(self.raw_gh(), self.URL)

    def test_non_redirect_http_error_propagates(self) -> None:
        opener = mock.Mock()
        opener.open.side_effect = urllib.error.HTTPError(
            self.URL, 500, "Server Error", {}, None
        )
        with mock.patch.object(
            mt.urllib.request, "build_opener", return_value=opener
        ):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                mt._download_artifact_bytes(self.raw_gh(), self.URL)
        self.assertEqual(caught.exception.code, 500)


# -------------------------------------------------------------------- wait
class WaitTest(MergeTrainTestCase):
    def test_wait_returns_terminal_run(self) -> None:
        self.set_runs(
            [
                {
                    "id": 1001,
                    "status": "completed",
                    "conclusion": "success",
                    "html_url": "https://example.test/run/1001",
                }
            ]
        )
        result = mt.wait_for_merger_run(
            self.reader,
            MANAGE_REPO,
            previous_run_ids={1000},
            timeout=5,
            poll=0.01,
            sleep=lambda _seconds: None,
            clock=lambda: 0.0,
        )
        self.assertEqual(result["run_id"], 1001)
        self.assertEqual(result["conclusion"], "success")

    def test_wait_times_out_without_new_run(self) -> None:
        ticks = iter([0.0, 0.0, 10.0])

        def clock() -> float:
            return next(ticks, 10.0)

        result = mt.wait_for_merger_run(
            self.reader,
            MANAGE_REPO,
            previous_run_ids=set(),
            timeout=5,
            poll=0.01,
            sleep=lambda _seconds: None,
            clock=clock,
        )
        self.assertTrue(result.get("timeout"))


# ------------------------------------------------------------- self-retry
class FakeClock:
    """Часы, которые двигает только sleep: детерминизм retry-цикла."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class RetryTest(MergeTrainTestCase):
    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.dict(
            os.environ,
            {
                mt.RETRY_BUDGET_ENV: "600",
                mt.RETRY_INTERVAL_ENV: "60",
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def dynamic_review(
        self, policy: mdm.ChannelPolicy, *, ready_after: int
    ) -> dict:
        """meta-review: pending на первых ready_after запросах, потом success."""
        calls = {"review": 0}

        def handler(path: str) -> dict:
            query = parse_qs(urlparse(path).query)
            name = (query.get("check_name") or [""])[0]
            if name == "meta-review":
                calls["review"] += 1
                if calls["review"] <= ready_after:
                    return {
                        "check_runs": [
                            review_run(status="in_progress", conclusion="")
                        ]
                    }
                return {"check_runs": [success_run()]}
            return {"check_runs": [native_run(name=name)]}

        self.reader.on_get(
            f"/repos/{policy.repository}/commits/{HEAD_SHA}/check-runs", handler
        )
        return calls

    def test_skip_only_cycle_retries_and_dispatches_when_ready(self) -> None:
        # Skip-only цикл (meta-review ещё идёт) не засыпает: train ждёт и
        # переоценивает канал, а когда review успешен -- диспатчит merger.
        policy = channel("aaa")
        self.setup_channel(policy)
        calls = self.dynamic_review(policy, ready_after=1)
        manifest = self.write_manifest(policy)
        clock = FakeClock()
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"],
            clock=clock,
            sleep=clock.sleep,
        )
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["retry"]["attempts"], 1)
        self.assertEqual(plan["retry"]["pending"], ["aaa"])
        # Ровно один отложенный повтор: пауза = interval, не tight-loop.
        self.assertEqual(clock.now, 60.0)
        self.assertEqual(len(self.app.posts), 1)
        self.assertIn("manual-dev-merge.yml/dispatches", self.app.posts[0][0])
        self.assertEqual(calls["review"], 2)

    def test_dispatch_cycle_does_not_retry(self) -> None:
        # Реально обработанный PR (dispatch был) завершает цикл без ожидания:
        # merger-event продолжит цепочку.
        policy = channel("aaa")
        self.setup_channel(policy)
        manifest = self.write_manifest(policy)
        clock = FakeClock()
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"],
            clock=clock,
            sleep=clock.sleep,
        )
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["retry"]["attempts"], 0)
        self.assertEqual(plan["retry"]["pending"], [])
        self.assertEqual(clock.now, 0.0)
        self.assertEqual(len(self.app.posts), 1)

    def test_empty_queue_does_not_retry(self) -> None:
        # Пустая очередь enabled-каналов (disabled отфильтрован policy'ю):
        # ждать нечего.
        manifest = self.write_manifest(channel("aaa", enabled=False))
        clock = FakeClock()
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"],
            clock=clock,
            sleep=clock.sleep,
        )
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual((plan.get("retry") or {}).get("attempts", 0), 0)
        self.assertEqual(clock.now, 0.0)
        self.assertEqual(self.app.posts, [])

    def test_retry_backoff_is_never_shorter_than_interval(self) -> None:
        # Fake time: каждый раунд ждёт ровно interval, суммарно -- budget,
        # поэтому повторов не больше budget/interval (нет tight-loop).
        policy = channel("aaa")
        self.setup_channel(policy)
        self.dynamic_review(policy, ready_after=10**6)
        manifest = self.write_manifest(policy)
        clock = FakeClock()
        sleeps: list[float] = []

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock.sleep(seconds)

        with mock.patch.dict(os.environ, {mt.RETRY_BUDGET_ENV: "180"}):
            code, _, stderr = self.run_cli(
                self.base_argv(manifest) + ["--apply"],
                clock=clock,
                sleep=sleep,
            )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(sleeps, [60.0, 60.0, 60.0])
        self.assertEqual(clock.now, 180.0)

    def test_skip_only_retry_is_bounded_by_budget(self) -> None:
        # meta-review всегда pending: повторяется ровно budget/interval
        # раундов и выходит, а не крутится бесконечно.
        policy = channel("aaa")
        self.setup_channel(policy)
        self.dynamic_review(policy, ready_after=10**6)
        manifest = self.write_manifest(policy)
        clock = FakeClock()
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"],
            clock=clock,
            sleep=clock.sleep,
        )
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["retry"]["attempts"], 10)
        self.assertEqual(clock.now, 600.0)
        self.assertEqual(self.app.posts, [])

    def test_terminal_skip_does_not_retry(self) -> None:
        policy = channel("aaa")
        self.setup_channel(policy, merged=True)
        manifest = self.write_manifest(policy)
        clock = FakeClock()
        code, stdout, _ = self.run_cli(
            self.base_argv(manifest) + ["--apply"],
            clock=clock,
            sleep=clock.sleep,
        )
        self.assertEqual(code, 0)
        plan = json.loads(stdout)
        self.assertEqual(plan["retry"]["attempts"], 0)
        self.assertEqual(plan["retry"]["pending"], [])
        self.assertEqual(clock.now, 0.0)

    def test_dry_run_does_not_retry(self) -> None:
        policy = channel("aaa")
        self.setup_channel(policy)
        self.dynamic_review(policy, ready_after=1)
        manifest = self.write_manifest(policy)
        clock = FakeClock()
        code, stdout, _ = self.run_cli(
            self.base_argv(manifest) + ["--dry-run"],
            clock=clock,
            sleep=clock.sleep,
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout)["retry"]["attempts"], 0)
        self.assertEqual(clock.now, 0.0)

    def test_budget_zero_disables_retry(self) -> None:
        with mock.patch.dict(os.environ, {mt.RETRY_BUDGET_ENV: "0"}):
            policy = channel("aaa")
            self.setup_channel(policy)
            self.dynamic_review(policy, ready_after=1)
            manifest = self.write_manifest(policy)
            clock = FakeClock()
            code, stdout, _ = self.run_cli(
                self.base_argv(manifest) + ["--apply"],
                clock=clock,
                sleep=clock.sleep,
            )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout)["retry"]["attempts"], 0)
        self.assertEqual(clock.now, 0.0)

    def test_self_retry_sleep_never_exceeds_cycle_budget(self) -> None:
        # (a) Жёсткий бюджет цикла: пауза self-retry ограничена остатком
        # бюджета, а не только retry_budget/interval: 60 + 40 = 100, дальше
        # цикл выходит, а не спит ещё 60с за дедлайном.
        policy = channel("aaa")
        self.setup_channel(policy)
        self.dynamic_review(policy, ready_after=10**6)
        manifest = self.write_manifest(policy)
        clock = FakeClock()
        sleeps: list[float] = []

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock.sleep(seconds)

        with mock.patch.dict(
            os.environ,
            {
                mt.RETRY_BUDGET_ENV: "600",
                mt.RETRY_INTERVAL_ENV: "60",
                mt.CYCLE_BUDGET_ENV: "100",
            },
        ):
            code, stdout, stderr = self.run_cli(
                self.base_argv(manifest) + ["--apply"],
                clock=clock,
                sleep=sleep,
            )
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(sleeps, [60.0, 40.0])
        self.assertEqual(clock.now, 100.0)
        self.assertEqual(plan["retry"]["attempts"], 2)
        self.assertLessEqual(clock.now, 100.0)

    def test_scan_loop_stops_at_cycle_budget_before_job_timeout(self) -> None:
        # (b) Оценка каналов не может съесть job timeout: после исчерпания
        # бюджета цикла оставшиеся каналы не читаются (deferred), цикл
        # завершается штатно с планом.
        policies = [
            channel(f"c-{index}", pr=index + 1, head_ref=f"manual/c-{index}")
            for index in range(3)
        ]
        clock = FakeClock()
        for policy in policies:
            self.setup_channel(
                policy,
                review_runs=[
                    review_run(status="in_progress", conclusion="")
                ],
            )
            pr_route = f"/repos/{policy.repository}/pulls/{policy.pr}"
            original = next(
                payload
                for prefix, payload in self.reader._gets
                if prefix == pr_route
            )

            def slow_payload(_path: str, original=original) -> dict:
                clock.now += 60.0
                return original

            self.reader.on_get(pr_route, slow_payload)
        manifest = self.write_manifest(*policies)
        with mock.patch.dict(
            os.environ,
            {
                mt.RETRY_BUDGET_ENV: "600",
                mt.RETRY_INTERVAL_ENV: "60",
                mt.CYCLE_BUDGET_ENV: "100",
            },
        ):
            code, stdout, stderr = self.run_cli(
                self.base_argv(manifest) + ["--apply"],
                clock=clock,
                sleep=clock.sleep,
            )
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        # Первый канал (0->60) и второй (60->120) оценены, третий -- нет.
        self.assertEqual(plan["scan_deferred"], ["c-2"])
        self.assertEqual(
            [d["channel_id"] for d in plan["decisions"]], ["c-0", "c-1"]
        )
        self.assertFalse(
            any("/pulls/3" in path for path in self.reader.gets),
            "канал за дедлайном не должен читаться",
        )
        self.assertEqual(plan["retry"]["attempts"], 0)
        self.assertEqual(clock.now, 120.0)

    def test_rate_limit_backoff_capped_by_cycle_budget(self) -> None:
        # 429 с большим Retry-After не спит дольше остатка бюджета цикла.
        policy = channel("aaa")
        self.setup_channel(policy)
        # meta-review 429 с Retry-After больше остатка бюджета цикла:
        # внутренний _api_get не спит (backoff 0), ошибка доходит до
        # evaluate_with_backoff, и пауза урезается до remaining.
        calls = {"n": 0}

        def rate_handler(path: str) -> dict:
            query = parse_qs(urlparse(path).query)
            name = (query.get("check_name") or [""])[0]
            if name != "meta-review":
                return {"check_runs": [native_run(name=name)]}
            calls["n"] += 1
            error = GitHubError(429, "rate limited", path)
            if calls["n"] >= 2:
                # Финальная ошибка (после внутреннего повтора _api_get):
                # Retry-After больше остатка бюджета цикла.
                error.retry_after = 500
            raise error

        self.reader.on_get(
            f"/repos/{policy.repository}/commits/{HEAD_SHA}/check-runs",
            rate_handler,
        )
        manifest = self.write_manifest(policy)
        clock = FakeClock()
        sleeps: list[float] = []

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock.sleep(seconds)

        with mock.patch.dict(
            os.environ,
            {
                mt.RETRY_BUDGET_ENV: "600",
                mt.RETRY_INTERVAL_ENV: "10",
                mt.CYCLE_BUDGET_ENV: "100",
                mdm.RETRY_BACKOFF_ENV: "0",
            },
        ):
            code, _stdout, stderr = self.run_cli(
                self.base_argv(manifest) + ["--apply"],
                clock=clock,
                sleep=sleep,
            )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(sleeps, [100.0])
        self.assertEqual(clock.now, 100.0)
        self.assertEqual(calls["n"], 2)  # 1 вызов + внутренний retry _api_get
        self.assertIn("class=http_429", stderr)

    def test_closed_channels_skipped_without_per_channel_reads(self) -> None:
        # (c) На большом манифесте заведомо закрытые/смерженные каналы
        # (нет в списке открытых PR) -- terminal skip без поканальных GET'ов
        # и не попадают в self-retry pending.
        count = mt.OPEN_PR_FILTER_MIN_CHANNELS
        policies = [
            channel(f"c-{index}", pr=index + 1, head_ref=f"manual/c-{index}")
            for index in range(count)
        ]
        open_policy = policies[1]  # pr=2
        self.setup_channel(open_policy)
        self.dynamic_review(open_policy, ready_after=10**6)
        self.reader.on_get(
            f"/repos/{open_policy.repository}/pulls?state=open",
            [{"number": open_policy.pr}],
        )
        manifest = self.write_manifest(*policies)
        clock = FakeClock()
        with mock.patch.dict(os.environ, {mt.RETRY_BUDGET_ENV: "60"}):
            code, stdout, stderr = self.run_cli(
                self.base_argv(manifest) + ["--apply"],
                clock=clock,
                sleep=clock.sleep,
            )
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["scan_filtered_terminal"], count - 1)
        self.assertEqual(len(plan["decisions"]), count)
        by_id = {d["channel_id"]: d for d in plan["decisions"]}
        for policy in policies:
            if policy is open_policy:
                continue
            self.assertEqual(by_id[policy.channel_id]["action"], "skip")
            self.assertIn("отсутствует в списке открытых PR", by_id[policy.channel_id]["reason"])
            self.assertFalse(
                any(
                    f"/pulls/{policy.pr}" in path
                    for path in self.reader.gets
                ),
                f"закрытый канал {policy.channel_id} не должен читаться",
            )
        self.assertEqual(plan["retry"]["pending"], [open_policy.channel_id])
        self.assertEqual(plan["retry"]["attempts"], 1)


# --------------------------------------- retry matrix acceptance (PR-M1)
class RetryMatrixTest(MergeTrainTestCase):
    """Acceptance-матрица PR-M1: один повтор, стоп, персистентность."""

    def tick(self) -> mt.RunHistory:
        """Новый тик train: история строится заново из runs payload."""
        runs = self._runs_payload()
        return mt.RunHistory(self.reader, MANAGE_REPO, runs, limit=len(runs))

    def evaluate_tick(
        self,
        policy: mdm.ChannelPolicy,
        *,
        retry: mt.RetryPolicy | None = None,
    ) -> mt.Decision:
        return mt.evaluate_channel(
            self.reader,
            policy,
            reviewer_app_id=REVIEWER_APP_ID,
            manage_app_id=MANAGE_APP_ID,
            pause_value="false",
            history=self.tick(),
            retry=retry,
        )

    def test_retryable_class_retries_exactly_once_then_stops(self) -> None:
        policy = channel()
        self.setup_channel(policy, review_runs=[unavailable_run(101)])
        self.add_run(
            910, HEAD_SHA, conclusion="failure", review_unavailable_run_id=101
        )
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            first = self.evaluate_tick(policy)
        self.assertTrue(first.dispatch)
        self.add_run(
            911, HEAD_SHA, conclusion="failure", review_unavailable_run_id=102
        )
        with redirect_stderr(stderr):
            second = self.evaluate_tick(policy)
        self.assertFalse(second.dispatch)
        log = stderr.getvalue()
        self.assertIn(
            "stage=meta_review attempt=1 cap=2 class=unavailable action=dispatch",
            log,
        )
        self.assertIn(
            "stage=meta_review attempt=2 cap=2 class=unavailable action=stop",
            log,
        )

    def test_content_class_never_retries_even_with_free_cap(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        self.add_run(910, HEAD_SHA, conclusion="failure", error_class="content")
        decision = self.evaluate_tick(
            policy, retry=mt.RetryPolicy(max_merge_failure_retries=99)
        )
        self.assertFalse(decision.dispatch)
        self.assertEqual(decision.retry_class, "content")

    def test_owner_class_never_retries_even_with_free_cap(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        self.add_run(910, HEAD_SHA, conclusion="failure", error_class="owner")
        decision = self.evaluate_tick(
            policy, retry=mt.RetryPolicy(max_merge_failure_retries=99)
        )
        self.assertFalse(decision.dispatch)
        self.assertEqual(decision.retry_class, "owner")

    def test_merge_failure_infra_retries_once_then_stops(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        self.add_run(910, HEAD_SHA, conclusion="failure", error_class="infra")
        self.assertTrue(self.evaluate_tick(policy).dispatch)
        self.add_run(911, HEAD_SHA, conclusion="failure", error_class="infra")
        self.assertFalse(self.evaluate_tick(policy).dispatch)

    def test_cached_reject_blocks_same_sha_and_new_sha_unblocks(self) -> None:
        policy = channel()
        self.setup_channel(policy, review_runs=[review_run(run_id=103)])
        # Первый тик: один dispatch merger'а для review-fix на exact SHA.
        first = self.evaluate_tick(policy)
        self.assertTrue(first.dispatch)
        self.assertTrue(first.review_fix)
        # Merger отработал reject: тот же SHA больше не диспатчится.
        self.add_run(
            905, HEAD_SHA, conclusion="failure", review_class="reject"
        )
        self.assertFalse(self.evaluate_tick(policy).dispatch)
        # PR переехал на новый head: reject нового SHA -- снова один dispatch.
        self.setup_channel(
            policy,
            sha=OTHER_SHA,
            review_runs=[review_run(run_id=104, sha=OTHER_SHA)],
        )
        decision = self.evaluate_tick(policy)
        self.assertTrue(decision.dispatch)
        self.assertEqual(decision.head_sha, OTHER_SHA)

    def test_head_changed_review_is_not_cached_reject(self) -> None:
        policy = channel()
        self.setup_channel(
            policy,
            review_runs=[
                review_run(
                    run_id=104,
                    title="meta-review: rejected",
                    summary=(
                        "Verdict: reject -- stale head: "
                        "head changed during review"
                    ),
                )
            ],
        )
        decision = self.evaluate_tick(policy)
        self.assertTrue(decision.dispatch)
        self.assertEqual(decision.retry_class, "stale")
        self.assertNotIn("cached meta-review reject", decision.reason)

    def test_counter_persists_between_ticks(self) -> None:
        policy = channel()
        self.setup_channel(policy, review_runs=[unavailable_run(101)])
        self.add_run(
            910, HEAD_SHA, conclusion="failure", review_unavailable_run_id=101
        )
        key = {
            "channel_id": policy.channel_id,
            "pr": policy.pr,
            "head_sha": HEAD_SHA,
            "stage": mt.STAGE_META_REVIEW,
        }
        # Два независимых «тика» строят историю из одних и тех же runs: счётчик
        # не в памяти процесса, а в DispatchRecord.
        self.assertEqual(self.tick().attempts(**key), 1)
        self.assertEqual(self.tick().attempts(**key), 1)
        decision = self.evaluate_tick(policy)
        self.assertTrue(decision.dispatch)
        self.assertEqual(decision.attempt, 1)

    def test_garbage_cap_keeps_previous_behavior_without_crash(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            resolved = mt.retry_policy({mt.MERGER_ATTEMPTS_ENV: "garbage"})
        self.assertEqual(
            resolved.max_merger_attempts, mt.DEFAULT_MAX_MERGER_ATTEMPTS
        )
        self.assertIn("WARNING", stderr.getvalue())
        self.assertTrue(self.evaluate_tick(policy, retry=resolved).dispatch)

    def test_audit_line_on_allowed_pre_review_retry(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        self.add_run(
            910, HEAD_SHA, conclusion="failure", meta_review_dispatched=False
        )
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            decision = self.evaluate_tick(policy)
        self.assertTrue(decision.dispatch)
        self.assertIn(
            "stage=pre_review attempt=1 cap=2 class=pre_review action=retry",
            stderr.getvalue(),
        )

    def test_audit_line_on_allowed_merge_failure_retry(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        self.add_run(910, HEAD_SHA, conclusion="failure", error_class="infra")
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            decision = self.evaluate_tick(policy)
        self.assertTrue(decision.dispatch)
        self.assertIn(
            "stage=merge_failure attempt=1 cap=1 class=infra action=retry",
            stderr.getvalue(),
        )

    def test_cancelled_merger_run_counts_as_attempt(self) -> None:
        # Отмена тоже потратила прогон: она входит в merger-attempt счётчик,
        # иначе цикл dispatch -> cancelled -> dispatch был бы бесконечным.
        policy = channel()
        self.setup_channel(policy, review_runs=[unavailable_run(101)])
        for run_id in (910, 911):
            self.add_run(
                run_id,
                HEAD_SHA,
                conclusion="cancelled",
                review_unavailable_run_id=run_id - 809,
            )
        decision = self.evaluate_tick(policy)
        self.assertFalse(decision.dispatch)
        self.assertIn("cap", decision.reason)

    def test_cancelled_merger_run_does_not_block_retry(self) -> None:
        # Но cancelled сам по себе не failure-барьер: повтор разрешён.
        policy = channel()
        self.setup_channel(policy)
        self.add_run(910, HEAD_SHA, conclusion="cancelled")
        self.assertTrue(self.evaluate_tick(policy).dispatch)

    def test_rate_limit_403_backs_off_instead_of_unreadable(self) -> None:
        # 403 с rate-limit -- retryable backoff, а не unreadable-skip.
        policy = channel("aaa")
        self.setup_channel(policy)
        calls = {"n": 0}

        def handler(path: str) -> dict:
            query = parse_qs(urlparse(path).query)
            name = (query.get("check_name") or [""])[0]
            if name != "meta-review":
                return {"check_runs": [native_run(name=name)]}
            calls["n"] += 1
            if calls["n"] == 1:
                return {
                    "check_runs": [
                        review_run(status="in_progress", conclusion="")
                    ]
                }
            if calls["n"] in (2, 3):
                # call 2 + внутренний retry _api_get (call 3) оба 403:
                # исчерпав внутренний повтор, ошибка доходит до train.
                raise GitHubError(403, "API rate limit exceeded", path)
            return {"check_runs": [success_run()]}

        self.reader.on_get(
            f"/repos/{policy.repository}/commits/{HEAD_SHA}/check-runs", handler
        )
        manifest = self.write_manifest(policy)
        clock = FakeClock()
        with mock.patch.dict(
            os.environ,
            {
                mt.RETRY_BUDGET_ENV: "600",
                mt.RETRY_INTERVAL_ENV: "10",
                mt.RETRY_BACKOFF_ENV: "60",
                # Внутренний retry _api_get -- без реального sleep в тесте.
                mdm.RETRY_BACKOFF_ENV: "0",
            },
        ):
            code, stdout, stderr = self.run_cli(
                self.base_argv(manifest) + ["--apply"],
                clock=clock,
                sleep=clock.sleep,
            )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(clock.now, 80.0)
        self.assertEqual(len(self.app.posts), 1)
        self.assertIn("class=http_403", stderr)
        self.assertEqual(json.loads(stdout)["unreadable"], {})

    def test_plain_403_is_unreadable_skip(self) -> None:
        # 403 без признаков лимита -- прежнее поведение: канал пропущен,
        # train продолжает работу.
        policy = channel("aaa")
        self.setup_channel(policy)
        self.reader.on_get(
            f"/repos/{policy.repository}/commits/{HEAD_SHA}/check-runs",
            lambda _path: (_ for _ in ()).throw(GitHubError(403, "Forbidden")),
        )
        manifest = self.write_manifest(policy)
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertIn("WARNING repository недоступен", stderr)
        plan = json.loads(stdout)
        self.assertIn(policy.channel_id, plan["unreadable"])
        self.assertEqual(self.app.posts, [])

    def test_rate_limit_backs_off_with_fake_clock(self) -> None:
        # 429 во время self-retry: пауза = max(interval, экспонента), а не
        # немедленный повтор.
        policy = channel("aaa")
        self.setup_channel(policy)
        calls = {"n": 0}

        def handler(path: str) -> dict:
            query = parse_qs(urlparse(path).query)
            name = (query.get("check_name") or [""])[0]
            if name != "meta-review":
                return {"check_runs": [native_run(name=name)]}
            calls["n"] += 1
            if calls["n"] == 1:
                return {
                    "check_runs": [
                        review_run(status="in_progress", conclusion="")
                    ]
                }
            if calls["n"] in (2, 3):
                # call 2 + внутренний retry _api_get (call 3) оба 429:
                # исчерпав внутренний повтор, ошибка доходит до train.
                raise GitHubError(429, "rate limited", path)
            return {"check_runs": [success_run()]}

        self.reader.on_get(
            f"/repos/{policy.repository}/commits/{HEAD_SHA}/check-runs", handler
        )
        manifest = self.write_manifest(policy)
        clock = FakeClock()
        with mock.patch.dict(
            os.environ,
            {
                mt.RETRY_BUDGET_ENV: "600",
                mt.RETRY_INTERVAL_ENV: "10",
                mt.RETRY_BACKOFF_ENV: "60",
                # Внутренний retry _api_get -- без реального sleep в тесте.
                mdm.RETRY_BACKOFF_ENV: "0",
            },
        ):
            code, stdout, stderr = self.run_cli(
                self.base_argv(manifest) + ["--apply"],
                clock=clock,
                sleep=clock.sleep,
            )
        self.assertEqual(code, 0, stderr)
        # раунд 1: interval 10; 429 -> backoff 60; раунд 2: interval 10; success.
        self.assertEqual(clock.now, 80.0)
        self.assertEqual(len(self.app.posts), 1)
        self.assertIn("class=http_429", stderr)
        self.assertIn("backoff 60s", stderr)
        self.assertEqual(calls["n"], 4)


class NativeRerunTest(MergeTrainTestCase):
    """Native rerun: только retryable conclusion и только в пределах cap'а."""

    RUN_URL = "/repos/free-autonomy-harness/fah-shell/actions/runs/10"

    def route_run_attempt(self, attempt: int) -> None:
        self.reader.on_get(
            self.RUN_URL,
            {"id": 10, "status": "completed", "run_attempt": attempt},
        )

    def test_retryable_native_conclusion_requests_one_rerun(self) -> None:
        policy = channel()
        self.setup_channel(
            policy, native_runs=[native_run(conclusion="cancelled")]
        )
        self.route_run_attempt(1)
        manifest = self.write_manifest(policy)
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(
            [path for path, _ in self.app.posts],
            [
                f"/repos/{policy.repository}/actions/runs/10/"
                "rerun-failed-jobs"
            ],
        )
        plan = json.loads(stdout)
        self.assertEqual(plan["dispatched"][0]["kind"], "native_rerun")
        self.assertIn(
            "stage=native attempt=1 cap=1 class=cancelled action=rerun",
            stderr,
        )

    def test_native_rerun_cap_reached_is_terminal_skip(self) -> None:
        policy = channel()
        self.setup_channel(
            policy, native_runs=[native_run(conclusion="timed_out")]
        )
        self.route_run_attempt(2)  # один rerun уже был
        manifest = self.write_manifest(policy)
        code, stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        decision = json.loads(stdout)["decisions"][0]
        self.assertEqual(decision["action"], "skip")
        self.assertIn("native rerun cap", decision["reason"])
        self.assertIn("attempt=2 cap=1 class=timed_out action=stop", stderr)

    def test_native_failure_is_never_rerun(self) -> None:
        policy = channel()
        self.setup_channel(
            policy, native_runs=[native_run(conclusion="failure")]
        )
        self.route_run_attempt(1)
        manifest = self.write_manifest(policy)
        code, _, _ = self.run_cli(self.base_argv(manifest) + ["--apply"])
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])

    def test_declarative_conclusions_list_controls_rerun(self) -> None:
        policy = channel()
        self.setup_channel(
            policy, native_runs=[native_run(conclusion="cancelled")]
        )
        self.route_run_attempt(1)
        manifest = self.write_manifest(policy)
        with mock.patch.dict(
            os.environ,
            {mt.NATIVE_RETRYABLE_CONCLUSIONS_ENV: "timed_out"},
        ):
            code, _, _ = self.run_cli(
                self.base_argv(manifest) + ["--apply"]
            )
        self.assertEqual(code, 0)
        # cancelled не входит в декларативный список -> rerun нет.
        self.assertEqual(self.app.posts, [])

    def test_failure_cannot_be_enabled_for_rerun_by_env(self) -> None:
        policy = channel()
        self.setup_channel(
            policy, native_runs=[native_run(conclusion="failure")]
        )
        self.route_run_attempt(1)
        manifest = self.write_manifest(policy)
        with mock.patch.dict(
            os.environ,
            {mt.NATIVE_RETRYABLE_CONCLUSIONS_ENV: "failure"},
        ):
            code, _, _ = self.run_cli(
                self.base_argv(manifest) + ["--apply"]
            )
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])


# --------------------------------------------------------------- auto channels
SHELL_REPO = "free-autonomy-harness/fah-shell"


def guard_fixture(ids: set[str], enabled: set[str]) -> str:
    """Guard-тест с двумя ожидаемыми множествами и len(POLICIES)."""
    id_lines = "\n".join(f'                "{item}",' for item in sorted(ids))
    enabled_lines = "\n".join(
        f'                "{item}",' for item in sorted(enabled)
    )
    return f'''"""Guard fixture."""
import unittest


class GuardTest(unittest.TestCase):
    def test_enabled_channels_are_exactly_the_current_open_wave(self) -> None:
        self.assertEqual(
            {{cid for cid, p in POLICIES.items() if p.enabled}},
            {{
{enabled_lines}
            }},
        )

    def test_required_channels_and_frozen_policy_are_exact(self) -> None:
        self.assertEqual(len(POLICIES), {len(ids)})
        self.assertEqual(
            set(POLICIES),
            {{
{id_lines}
            }},
        )
'''


def auto_check_runs_handler(runs_by_name: dict[str, list[dict]]):
    """check-runs: с ``check_name`` -- только это имя, без него -- все runs.

    channel_gen.scan читает ВСЕ runs одним запросом, а classify_meta_review/
    native_check_verdict спрашивают по имени.
    """

    def handler(path: str) -> dict:
        query = parse_qs(urlparse(path).query)
        name = (query.get("check_name") or [""])[0]
        if name:
            return {"check_runs": runs_by_name.get(name, [])}
        runs = [run for group in runs_by_name.values() for run in group]
        return {"check_runs": runs}

    return handler


class AutoChannelsFlagTest(unittest.TestCase):
    def test_unset_or_empty_is_off(self) -> None:
        for env in ({}, {mt.AUTO_CHANNELS_ENV: ""}, {mt.AUTO_CHANNELS_ENV: "  "}):
            enabled, _reason = mt.auto_channels_flag(env)
            self.assertFalse(enabled, env)

    def test_true_values_enable(self) -> None:
        for raw in ("1", "true", "TRUE", " yes ", "on"):
            enabled, _reason = mt.auto_channels_flag({mt.AUTO_CHANNELS_ENV: raw})
            self.assertTrue(enabled, raw)

    def test_garbage_is_off_with_warning(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            enabled, reason = mt.auto_channels_flag({mt.AUTO_CHANNELS_ENV: "maybe"})
        self.assertFalse(enabled)
        self.assertIn("некорректен", reason)
        self.assertIn("WARNING", stderr.getvalue())


class AutoChannelsTest(MergeTrainTestCase):
    REPO = SHELL_REPO

    # ------------------------------------------------------------- fixtures
    def write_guard(self, ids: set[str], enabled: set[str]) -> str:
        fd, path = tempfile.mkstemp(suffix=".py")
        os.close(fd)
        self._temp_files.append(path)
        Path(path).write_text(guard_fixture(ids, enabled), encoding="utf-8")
        return path

    def route_open_pulls(self, pulls: list[dict], repo: str | None = None) -> None:
        self.reader.on_get(f"/repos/{repo or self.REPO}/pulls?state=open", pulls)

    def route_target_pull(
        self,
        policy: mdm.ChannelPolicy,
        *,
        sha: str = OTHER_SHA,
        review_runs: list[dict] | None = None,
        native_runs: dict[str, list[dict]] | None = None,
        file_names: list[str] | None = None,
        meta_review_error: int = 0,
        labels: list[dict] | None = None,
    ) -> None:
        repo = policy.repository
        names = file_names or ["src/a.py", "src/b.py"]
        entries = [file_entry(name) for name in names]
        # files -- раньше PR: FakeGitHub матчит по prefix, а /pulls/N/files
        # начинается с /pulls/N.
        self.reader.on_get(f"/repos/{repo}/pulls/{policy.pr}/files", entries)
        self.reader.on_get(
            f"/repos/{repo}/pulls/{policy.pr}",
            pr_payload(
                policy, sha=sha, changed_files=len(entries), labels=labels
            ),
        )
        runs_by_name: dict[str, list[dict]] = {}
        for name in policy.native_checks:
            runs_by_name[name] = (
                native_runs[name]
                if native_runs is not None and name in native_runs
                else [native_run(name=name, sha=sha)]
            )
        runs_by_name["meta-review"] = review_runs or []
        base_handler = auto_check_runs_handler(runs_by_name)

        def handler(path: str) -> dict:
            if meta_review_error:
                query = parse_qs(urlparse(path).query)
                name = (query.get("check_name") or [""])[0]
                if name == "meta-review":
                    raise GitHubError(meta_review_error, "meta-review read failed", path)
            return base_handler(path)

        self.reader.on_get(
            f"/repos/{repo}/commits/{sha}/check-runs",
            handler,
        )

    def route_policy_main(self, *policies: mdm.ChannelPolicy) -> None:
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml?ref=main",
            contents_payload(policy_document(*policies)),
        )

    def route_policy_at(self, ref: str, *policies: mdm.ChannelPolicy) -> None:
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml?ref={ref}",
            contents_payload(policy_document(*policies)),
        )

    def route_manage_open_pulls(self, pulls: list[dict]) -> None:
        self.reader.on_get(f"/repos/{MANAGE_REPO}/pulls?state=open", pulls)

    def run_auto(
        self,
        manifest: str,
        guard: str,
        *extra: str,
        env_value: str = "true",
    ) -> tuple[int, str, str]:
        with mock.patch.dict(os.environ, {mt.AUTO_CHANNELS_ENV: env_value}):
            return self.run_cli(
                self.base_argv(manifest)
                + ["--guard-test", guard, *extra]
            )

    def ready_scenario(self) -> tuple[mdm.ChannelPolicy, mdm.ChannelPolicy, str, str]:
        """Существующий (draft) канал + готовый PR без канала."""
        existing = channel(
            "shell-1", repository=self.REPO, pr=1, head_ref="feat/existing"
        )
        self.setup_channel(existing, draft=True)
        target = channel(
            "fah-shell-5",
            repository=self.REPO,
            pr=5,
            head_ref="feat/new",
            native_checks=("unit", "parity"),
        )
        self.route_target_pull(target, review_runs=[success_run(sha=OTHER_SHA)])
        self.route_open_pulls([{"number": 5}])
        manifest = self.write_manifest(existing)
        guard = self.write_guard({"shell-1"}, {"shell-1"})
        self.route_policy_main(existing)
        self.route_manage_open_pulls([])
        return existing, target, manifest, guard

    # ---------------------------------------------------------------- tests
    def test_unconfirmed_label_skips_auto_channel_proposal(self) -> None:
        existing, target, manifest, guard = self.ready_scenario()
        self.route_target_pull(
            target,
            review_runs=[success_run(sha=OTHER_SHA)],
            labels=[{"name": mdm.DEFAULT_PR_UNCONFIRMED_LABEL}],
        )
        code, stdout, _ = self.run_auto(manifest, guard, "--dry-run")
        self.assertEqual(code, 0)
        plan = json.loads(stdout)
        auto = plan["auto_channels"]
        self.assertEqual(auto["proposed"], [])
        self.assertTrue(
            any(
                mdm.DEFAULT_PR_UNCONFIRMED_LABEL in str(item.get("reason"))
                for item in auto["skipped"]
            )
        )

    def test_flag_off_makes_no_scan_calls(self) -> None:
        existing = channel(
            "shell-1", repository=self.REPO, pr=1, head_ref="feat/existing"
        )
        self.setup_channel(existing, draft=True)
        manifest = self.write_manifest(existing)
        guard = self.write_guard({"shell-1"}, {"shell-1"})
        code, stdout, _stderr = self.run_auto(manifest, guard, "--apply", env_value="")
        self.assertEqual(code, 0)
        plan = json.loads(stdout)
        self.assertFalse(plan["auto_channels"]["enabled"])
        self.assertEqual(plan["auto_channels"]["proposed"], [])
        self.assertFalse(
            [path for path in self.reader.gets if "/pulls?state=open" in path],
            "флаг off не должен сканировать открытые PR",
        )

    def test_garbage_flag_is_off_and_does_not_scan(self) -> None:
        existing = channel(
            "shell-1", repository=self.REPO, pr=1, head_ref="feat/existing"
        )
        self.setup_channel(existing, draft=True)
        manifest = self.write_manifest(existing)
        guard = self.write_guard({"shell-1"}, {"shell-1"})
        code, stdout, stderr = self.run_auto(
            manifest, guard, "--apply", env_value="garbage"
        )
        self.assertEqual(code, 0)
        self.assertIn("WARNING", stderr)
        plan = json.loads(stdout)
        self.assertFalse(plan["auto_channels"]["enabled"])
        self.assertEqual(plan["auto_channels"]["proposed"], [])
        self.assertFalse(
            [path for path in self.reader.gets if "/pulls?state=open" in path]
        )

    def test_flag_on_proposes_ready_pr_and_stays_read_only(self) -> None:
        _existing, target, manifest, guard = self.ready_scenario()
        secret = "ghp_" + "s" * 24
        with mock.patch.dict(os.environ, {"GH_TOKEN": secret}):
            code, stdout, stderr = self.run_auto(manifest, guard, "--apply")
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        auto = plan["auto_channels"]
        self.assertTrue(auto["enabled"])
        self.assertEqual(len(auto["proposed"]), 1, auto["skipped"])
        proposal = auto["proposed"][0]
        self.assertEqual(proposal["channel_id"], target.channel_id)
        self.assertEqual(proposal["repository"], self.REPO)
        self.assertEqual(proposal["pr"], 5)
        self.assertEqual(proposal["head_sha"], OTHER_SHA)
        self.assertIn(f"  {target.channel_id}:", proposal["manifest_text"])
        self.assertIn(f'"{target.channel_id}"', proposal["guard_text"])
        self.assertTrue(
            proposal["pr_title"].startswith(f"[auto-channel] {target.channel_id}")
        )
        self.assertNotIn(secret, stdout)
        # train ничего не мутирует: ни dispatch'а, ни записи.
        self.assertEqual(self.app.posts, [])

    def test_no_proposal_without_meta_review_approve(self) -> None:
        existing = channel(
            "shell-1", repository=self.REPO, pr=1, head_ref="feat/existing"
        )
        self.setup_channel(existing, draft=True)
        target = channel(
            "fah-shell-5",
            repository=self.REPO,
            pr=5,
            head_ref="feat/new",
            native_checks=("unit", "parity"),
        )
        # meta-review нет вовсе: native success сам по себе не канал.
        self.route_target_pull(target, review_runs=[])
        self.route_open_pulls([{"number": 5}])
        manifest = self.write_manifest(existing)
        guard = self.write_guard({"shell-1"}, {"shell-1"})
        self.route_policy_main(existing)
        self.route_manage_open_pulls([])
        code, stdout, _ = self.run_auto(manifest, guard, "--apply")
        self.assertEqual(code, 0)
        plan = json.loads(stdout)
        auto = plan["auto_channels"]
        self.assertEqual(auto["proposed"], [])
        self.assertEqual(len(auto["meta_review_dispatches"]), 1, auto)
        entry = auto["meta_review_dispatches"][0]
        self.assertEqual(entry["channel_id"], "fah-shell-5")
        self.assertEqual(entry["pr"], 5)
        self.assertEqual(entry["head_sha"], OTHER_SHA)
        # apply-фаза сама запустила review (харнес, не оператор):
        self.assertEqual(len(self.app.posts), 1, self.app.posts)
        path, payload = self.app.posts[0]
        self.assertEqual(path, "/repos/free-autonomy-harness/fah-verify/dispatches")
        self.assertEqual(payload["event_type"], "meta-review")
        client = payload["client_payload"]
        self.assertEqual(client["mode"], "manual-channel")
        self.assertEqual(client["channel_id"], "fah-shell-5")
        self.assertEqual(client["head_sha"], OTHER_SHA)
        dispatched = [
            item for item in plan["dispatched"] if item.get("kind") == "meta_review"
        ]
        self.assertEqual(len(dispatched), 1)
        self.assertTrue(dispatched[0]["dispatched"])

    def test_unavailable_auto_candidate_is_redispatched_within_cap(self) -> None:
        # Live-кейс 31.12: свежий head получил unavailable в бурсте 429;
        # panel восстановилась, но auto-путь кандидата больше не трогал
        # (kind=unavailable -> skip навсегда). В пределах cap'а повторов
        # (max_merger_attempts=2, unavailable_count=1) харнес обязан
        # передиспатчить meta-review сам.
        existing = channel(
            "shell-1", repository=self.REPO, pr=1, head_ref="feat/existing"
        )
        self.setup_channel(existing, draft=True)
        target = channel(
            "fah-shell-5",
            repository=self.REPO,
            pr=5,
            head_ref="feat/new",
            native_checks=("unit", "parity"),
        )
        self.route_target_pull(target, review_runs=[unavailable_run(101, OTHER_SHA)])
        self.route_open_pulls([{"number": 5}])
        manifest = self.write_manifest(existing)
        guard = self.write_guard({"shell-1"}, {"shell-1"})
        self.route_policy_main(existing)
        self.route_manage_open_pulls([])
        code, stdout, _ = self.run_auto(manifest, guard, "--apply")
        self.assertEqual(code, 0)
        plan = json.loads(stdout)
        auto = plan["auto_channels"]
        self.assertEqual(auto["proposed"], [])
        self.assertEqual(len(auto["meta_review_dispatches"]), 1, auto)
        self.assertEqual(auto["meta_review_dispatches"][0]["channel_id"], "fah-shell-5")

    def test_unavailable_auto_candidate_stops_at_cap(self) -> None:
        # Два unavailable подряд на SHA = cap исчерпан (как в канальном
        # пути): кандидат скипается, передиспатча нет.
        existing = channel(
            "shell-1", repository=self.REPO, pr=1, head_ref="feat/existing"
        )
        self.setup_channel(existing, draft=True)
        target = channel(
            "fah-shell-5",
            repository=self.REPO,
            pr=5,
            head_ref="feat/new",
            native_checks=("unit", "parity"),
        )
        self.route_target_pull(
            target,
            review_runs=[unavailable_run(101, OTHER_SHA), unavailable_run(102, OTHER_SHA)],
        )
        self.route_open_pulls([{"number": 5}])
        manifest = self.write_manifest(existing)
        guard = self.write_guard({"shell-1"}, {"shell-1"})
        self.route_policy_main(existing)
        self.route_manage_open_pulls([])
        code, stdout, _ = self.run_auto(manifest, guard, "--apply")
        self.assertEqual(code, 0)
        auto = json.loads(stdout)["auto_channels"]
        self.assertEqual(auto["meta_review_dispatches"], [])
        self.assertTrue(
            any("unavailable" in item["reason"] for item in auto["skipped"]),
            auto["skipped"],
        )

    def test_meta_review_api_error_skips_candidate(self) -> None:
        # 5xx на чтении meta-review -- сбой одного кандидата: train скипает
        # его с причиной, а не падает целиком.
        existing = channel(
            "shell-1", repository=self.REPO, pr=1, head_ref="feat/existing"
        )
        self.setup_channel(existing, draft=True)
        target = channel(
            "fah-shell-5",
            repository=self.REPO,
            pr=5,
            head_ref="feat/new",
            native_checks=("unit", "parity"),
        )
        self.route_target_pull(target, meta_review_error=500)
        self.route_open_pulls([{"number": 5}])
        manifest = self.write_manifest(existing)
        guard = self.write_guard({"shell-1"}, {"shell-1"})
        self.route_policy_main(existing)
        self.route_manage_open_pulls([])
        code, stdout, _ = self.run_auto(manifest, guard, "--apply")
        self.assertEqual(code, 0)
        auto = json.loads(stdout)["auto_channels"]
        self.assertEqual(auto["proposed"], [])
        self.assertTrue(
            any("HTTP 500" in item["reason"] for item in auto["skipped"]),
            auto["skipped"],
        )

    def test_no_proposal_when_native_check_fails(self) -> None:
        existing = channel(
            "shell-1", repository=self.REPO, pr=1, head_ref="feat/existing"
        )
        self.setup_channel(existing, draft=True)
        target = channel(
            "fah-shell-5",
            repository=self.REPO,
            pr=5,
            head_ref="feat/new",
            native_checks=("unit", "parity"),
        )
        self.route_target_pull(
            target,
            review_runs=[success_run(sha=OTHER_SHA)],
            native_runs={"unit": [native_run(name="unit", sha=OTHER_SHA, conclusion="failure")]},
        )
        self.route_open_pulls([{"number": 5}])
        manifest = self.write_manifest(existing)
        guard = self.write_guard({"shell-1"}, {"shell-1"})
        self.route_policy_main(existing)
        self.route_manage_open_pulls([])
        code, stdout, _ = self.run_auto(manifest, guard, "--apply")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout)["auto_channels"]["proposed"], [])

    def test_existing_channel_is_not_proposed_twice(self) -> None:
        existing = channel(
            "shell-1", repository=self.REPO, pr=5, head_ref="feat/new"
        )
        self.setup_channel(existing, draft=True)
        self.route_open_pulls([{"number": 5}])
        manifest = self.write_manifest(existing)
        guard = self.write_guard({"shell-1"}, {"shell-1"})
        self.route_policy_main(existing)
        self.route_manage_open_pulls([])
        code, stdout, _ = self.run_auto(manifest, guard, "--apply")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout)["auto_channels"]["proposed"], [])

    def test_duplicate_head_ref_is_not_proposed(self) -> None:
        existing = channel(
            "shell-1", repository=self.REPO, pr=1, head_ref="feat/new"
        )
        self.setup_channel(existing, draft=True)
        target = channel(
            "fah-shell-5",
            repository=self.REPO,
            pr=5,
            head_ref="feat/new",
            native_checks=("unit", "parity"),
        )
        self.route_target_pull(target, review_runs=[success_run(sha=OTHER_SHA)])
        self.route_open_pulls([{"number": 5}])
        manifest = self.write_manifest(existing)
        guard = self.write_guard({"shell-1"}, {"shell-1"})
        self.route_policy_main(existing)
        self.route_manage_open_pulls([])
        code, stdout, _ = self.run_auto(manifest, guard, "--apply")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout)["auto_channels"]["proposed"], [])

    def test_open_policy_draft_blocks_duplicate_proposal(self) -> None:
        existing = channel(
            "shell-1", repository=self.REPO, pr=1, head_ref="feat/existing"
        )
        self.setup_channel(existing, draft=True)
        target = channel(
            "fah-shell-5",
            repository=self.REPO,
            pr=5,
            head_ref="feat/new",
            native_checks=("unit", "parity"),
        )
        self.route_target_pull(target, review_runs=[success_run(sha=OTHER_SHA)])
        self.route_open_pulls([{"number": 5}])
        manifest = self.write_manifest(existing)
        guard = self.write_guard({"shell-1"}, {"shell-1"})
        self.route_policy_main(existing)
        draft_sha = "d" * 40
        self.route_manage_open_pulls(
            [{"number": 9, "head": {"sha": draft_sha}}]
        )
        self.route_policy_at(draft_sha, target)
        code, stdout, _ = self.run_auto(manifest, guard, "--apply")
        self.assertEqual(code, 0)
        auto = json.loads(stdout)["auto_channels"]
        self.assertEqual(auto["proposed"], [])
        self.assertTrue(
            any(
                "policy-PR #9" in item["reason"] for item in auto["skipped"]
            ),
            auto["skipped"],
        )

    def test_policy_pr_is_left_to_self_channel(self) -> None:
        # Policy-PR не получает обычный add-канал: его self-канал добавляет
        # channel_gen self после создания PR (иначе E-DUP-PR на одном PR).
        existing = channel(
            "fah-manage-settings-1",
            repository=MANAGE_REPO,
            pr=1,
            head_ref="feat/existing",
            native_checks=("test",),
        )
        self.setup_channel(existing, draft=True)
        target = channel(
            "fah-manage-settings-9",
            repository=MANAGE_REPO,
            pr=9,
            head_ref="policy/wave",
            native_checks=("test",),
        )
        self.route_target_pull(
            target,
            review_runs=[success_run(sha=OTHER_SHA)],
            file_names=["manual-dev-channels.yml", "tests/test_manual_dev_merge.py"],
        )
        self.route_open_pulls([{"number": 9}], repo=MANAGE_REPO)
        manifest = self.write_manifest(existing)
        guard = self.write_guard({"fah-manage-settings-1"}, {"fah-manage-settings-1"})
        self.route_policy_main(existing)
        code, stdout, _ = self.run_auto(manifest, guard, "--apply")
        self.assertEqual(code, 0)
        auto = json.loads(stdout)["auto_channels"]
        self.assertEqual(auto["proposed"], [])
        self.assertTrue(
            any("self" in item["reason"] for item in auto["skipped"]),
            auto["skipped"],
        )

    def test_merger_code_pr_touching_policy_files_is_a_candidate(self) -> None:
        # Merger-code PR (fah-manage-settings) может затрагивать
        # tests/test_manual_dev_merge.py, но он не policy-PR: policy-PR —
        # ровно два policy-файла (как в channel_gen self_channel).  Раньше
        # пересечение путей навсегда скипало такой PR (manage#461).
        existing = channel(
            "fah-manage-settings-1",
            repository=MANAGE_REPO,
            pr=1,
            head_ref="feat/existing",
            native_checks=("test",),
        )
        self.setup_channel(existing, draft=True)
        target = channel(
            "fah-manage-settings-461",
            repository=MANAGE_REPO,
            pr=461,
            head_ref="fix/merger-code",
            native_checks=("test",),
        )
        self.route_target_pull(
            target,
            review_runs=[success_run(sha=OTHER_SHA)],
            file_names=[
                "scripts/merge_train.py",
                "tests/test_manual_dev_merge.py",
                "tests/test_merge_train.py",
            ],
        )
        self.route_open_pulls([{"number": 461}], repo=MANAGE_REPO)
        manifest = self.write_manifest(existing)
        guard = self.write_guard(
            {"fah-manage-settings-1"}, {"fah-manage-settings-1"}
        )
        self.route_policy_main(existing)
        code, stdout, _ = self.run_auto(manifest, guard, "--apply")
        self.assertEqual(code, 0)
        auto = json.loads(stdout)["auto_channels"]
        self.assertEqual(len(auto["proposed"]), 1, auto["skipped"])
        self.assertEqual(auto["proposed"][0]["channel_id"], "fah-manage-settings-461")
        self.assertFalse(
            any("self" in item["reason"] for item in auto["skipped"]),
            auto["skipped"],
        )

    def drifted_scenario(
        self,
        *,
        gate_fails: bool = False,
    ) -> tuple[mdm.ChannelPolicy, mdm.ChannelPolicy, str, str]:
        """Enabled-канал с дрейфом allowed_paths + merge-ready PR (fah-verify#65)."""
        drifted = channel(
            "fah-shell-5",
            repository=self.REPO,
            pr=5,
            head_ref="feat/new",
            native_checks=("unit", "parity"),
            allowed_paths=("src/old.py", "src/old2.py"),
        )
        self.setup_channel(drifted, draft=True)
        target = channel(
            "fah-shell-5",
            repository=self.REPO,
            pr=5,
            head_ref="feat/new",
            native_checks=("unit", "parity"),
            allowed_paths=("src/a.py", "src/b.py"),
        )
        native_runs = (
            {
                "unit": [
                    native_run(name="unit", sha=OTHER_SHA, conclusion="failure")
                ]
            }
            if gate_fails
            else None
        )
        self.route_target_pull(
            target,
            review_runs=[success_run(sha=OTHER_SHA)],
            native_runs=native_runs,
        )
        self.route_open_pulls([{"number": 5}])
        manifest = self.write_manifest(drifted)
        guard = self.write_guard({"fah-shell-5"}, {"fah-shell-5"})
        self.route_policy_main(drifted)
        self.route_manage_open_pulls([])
        return drifted, target, manifest, guard

    def test_drifted_existing_channel_gets_superseded_suffix_proposal(self) -> None:
        drifted, _target, manifest, guard = self.drifted_scenario()
        code, stdout, stderr = self.run_auto(manifest, guard, "--apply")
        self.assertEqual(code, 0, stderr)
        auto = json.loads(stdout)["auto_channels"]
        self.assertEqual(len(auto["proposed"]), 1, auto["skipped"])
        proposal = auto["proposed"][0]
        self.assertEqual(proposal["channel_id"], "fah-shell-5b")
        self.assertEqual(proposal["repository"], self.REPO)
        self.assertEqual(proposal["pr"], 5)
        self.assertEqual(proposal["head_ref"], "feat/new")
        self.assertEqual(proposal["head_sha"], OTHER_SHA)
        self.assertEqual(proposal["allowed_paths"], ["src/a.py", "src/b.py"])
        self.assertTrue(
            proposal["pr_title"].startswith("[auto-channel] fah-shell-5b")
        )
        self.assertIn("fah-shell-5b: policy", proposal["pr_title"])
        # В манифесте оба блока: старая запись нетронута (audit, I6),
        # новая -- суффикс-id с точными live-путями.
        manifest_text = proposal["manifest_text"]
        self.assertIn("  fah-shell-5:\n", manifest_text)
        self.assertIn("  fah-shell-5b:\n", manifest_text)
        old_block, new_block = manifest_text.split("  fah-shell-5b:\n", 1)
        self.assertIn("- src/old.py\n", old_block)
        self.assertIn("- src/old2.py\n", old_block)
        self.assertNotIn("src/a.py", old_block)
        self.assertIn("      - src/a.py\n", new_block)
        self.assertIn("      - src/b.py\n", new_block)
        self.assertNotIn("src/old.py", new_block)
        self.assertIn('"fah-shell-5b"', proposal["guard_text"])
        self.assertIn('"fah-shell-5"', proposal["guard_text"])
        self.assertIn("fah-shell-5", proposal["pr_body"])
        # Исходный манифест на диске train не меняет (read-only).
        self.assertEqual(Path(manifest).read_text(encoding="utf-8").count("fah-shell-5b"), 0)
        self.assertFalse(json.loads(stdout)["auto_channels"]["skipped"])
        self.assertEqual(self.app.posts, [])

    def test_drifted_channel_proposal_skips_when_pr_not_merge_ready(self) -> None:
        _drifted, _target, manifest, guard = self.drifted_scenario(
            gate_fails=True
        )
        code, stdout, _ = self.run_auto(manifest, guard, "--apply")
        self.assertEqual(code, 0)
        auto = json.loads(stdout)["auto_channels"]
        self.assertEqual(auto["proposed"], [])
        self.assertTrue(
            any(
                "drifted" in item["reason"] and "missing-native" in item["reason"]
                for item in auto["skipped"]
            ),
            auto["skipped"],
        )

    def test_drifted_channel_blocked_when_fresh_channel_already_in_main(self) -> None:
        drifted, target, manifest, guard = self.drifted_scenario()
        fresh = channel(
            "fah-shell-5b",
            repository=self.REPO,
            pr=5,
            head_ref="feat/new",
            native_checks=("unit", "parity"),
            allowed_paths=("src/a.py", "src/b.py"),
        )
        # live main уже содержит свежий канал с тем же набором путей: proposal
        # не нужен (повторный create дал бы E-DUP-PR/HEAD).
        self.route_policy_main(drifted, fresh)
        code, stdout, _ = self.run_auto(manifest, guard, "--apply")
        self.assertEqual(code, 0)
        auto = json.loads(stdout)["auto_channels"]
        self.assertEqual(auto["proposed"], [])
        self.assertTrue(
            any("fah-shell-5b" in item["reason"] for item in auto["skipped"]),
            auto["skipped"],
        )

    def test_drifted_channel_blocked_when_fresh_channel_in_open_policy_pr(self) -> None:
        drifted, target, manifest, guard = self.drifted_scenario()
        fresh = channel(
            "fah-shell-5b",
            repository=self.REPO,
            pr=5,
            head_ref="feat/new",
            native_checks=("unit", "parity"),
            allowed_paths=("src/a.py", "src/b.py"),
        )
        draft_sha = "d" * 40
        self.route_manage_open_pulls([{"number": 9, "head": {"sha": draft_sha}}])
        self.route_policy_at(draft_sha, drifted, fresh)
        code, stdout, _ = self.run_auto(manifest, guard, "--apply")
        self.assertEqual(code, 0)
        auto = json.loads(stdout)["auto_channels"]
        self.assertEqual(auto["proposed"], [])
        self.assertTrue(
            any(
                "policy-PR #9" in item["reason"] for item in auto["skipped"]
            ),
            auto["skipped"],
        )

    def test_drifted_channel_not_proposed_when_local_second_channel_covers_live(self) -> None:
        drifted, target, _manifest, guard = self.drifted_scenario()
        fresh = channel(
            "fah-shell-5b",
            repository=self.REPO,
            pr=5,
            head_ref="feat/new",
            native_checks=("unit", "parity"),
            allowed_paths=("src/a.py", "src/b.py"),
        )
        manifest = self.write_manifest(drifted, fresh)
        guard = self.write_guard(
            {"fah-shell-5", "fah-shell-5b"}, {"fah-shell-5", "fah-shell-5b"}
        )
        self.route_policy_main(drifted, fresh)
        code, stdout, _ = self.run_auto(manifest, guard, "--apply")
        self.assertEqual(code, 0)
        auto = json.loads(stdout)["auto_channels"]
        self.assertEqual(auto["proposed"], [])

    def test_drifted_channel_suffix_skips_already_taken_id(self) -> None:
        drifted, target, manifest, guard = self.drifted_scenario()
        # Чужой канал с id-суффиксом b (другой PR) занят в main: новый
        # получает следующий свободный суффикс c.
        foreign = channel(
            "fah-shell-5b",
            repository=self.REPO,
            pr=77,
            head_ref="feat/other",
            native_checks=("unit", "parity"),
            allowed_paths=("src/x.py",),
        )
        self.route_policy_main(drifted, foreign)
        code, stdout, stderr = self.run_auto(manifest, guard, "--apply")
        self.assertEqual(code, 0, stderr)
        auto = json.loads(stdout)["auto_channels"]
        self.assertEqual(len(auto["proposed"]), 1, auto["skipped"])
        self.assertEqual(auto["proposed"][0]["channel_id"], "fah-shell-5c")

    def test_offline_gate_failure_skips_proposal(self) -> None:
        _existing, _target, manifest, guard = self.ready_scenario()
        with mock.patch.object(
            mt, "offline_channel_gate", return_value=["E-GUARD-ID -: broken"]
        ):
            code, stdout, _ = self.run_auto(manifest, guard, "--apply")
        self.assertEqual(code, 0)
        auto = json.loads(stdout)["auto_channels"]
        self.assertEqual(auto["proposed"], [])
        self.assertTrue(
            any("offline gate" in item["reason"] for item in auto["skipped"])
        )

    def test_offline_channel_gate_accepts_generated_draft(self) -> None:
        existing = channel(
            "shell-1", repository=self.REPO, pr=1, head_ref="feat/existing"
        )
        manifest_text = (
            "version: 1\nowner: free-autonomy-harness\nchannels:\n"
            "  shell-1:\n"
            "    enabled: true\n"
            f"    repository: {existing.repository}\n"
            "    base_ref: main\n"
            f"    head_ref: {existing.head_ref}\n"
            f"    pr: {existing.pr}\n"
            "    native_checks: [unit]\n"
            "    issue: null\n"
            "    issue_repo: null\n"
            "    allowed_paths:\n"
            "      - src/a.py\n"
        )
        guard = guard_fixture({"shell-1"}, {"shell-1"})
        self.assertEqual(mt.offline_channel_gate(manifest_text, guard), [])
        broken = guard_fixture({"shell-1", "ghost-2"}, {"shell-1"})
        errors = mt.offline_channel_gate(manifest_text, broken)
        self.assertTrue(any("E-GUARD-ID" in error for error in errors), errors)


# ------------------------------------------------- policy-PR bootstrap
POLICY_PR_NUMBER = 300
POLICY_PR_BRANCH = "auto/channel/fah-shell-77-abc123"
POLICY_PR_TITLE = (
    "[auto-channel] fah-shell-77: policy для free-autonomy-harness/fah-shell#77"
)
POLICY_SELF_ID = f"fah-manage-settings-{POLICY_PR_NUMBER}"


class PolicyPrBootstrapTest(MergeTrainTestCase):
    """Bootstrap-dispatch policy-PR: self-канал живёт только в ветке.

    Train доставляет merger'у ровно один dispatch на (policy-PR, exact head)
    через policy_ref; все merge-гейты (native, meta-review, exact SHA,
    строгая форма записи) остаются в merger'е.
    """

    def setUp(self) -> None:
        super().setUp()
        # Общие маршруты check-runs/statuses/issues для всех bootstrap-тестов:
        # по умолчанию required checks policy-PR success на exact head, чтобы
        # тесты прочих гейтов шли прежним путём dispatch'а.  Тесты дефера
        # переопределяют содержимое через set_bootstrap_checks().
        self.bootstrap_checks: dict[str, dict[str, list[dict]]] = {
            HEAD_SHA: self._default_bootstrap_runs(HEAD_SHA),
            OTHER_SHA: self._default_bootstrap_runs(OTHER_SHA, run_id=11),
        }
        self.bootstrap_statuses: dict[str, list[dict]] = {}
        self.bootstrap_checks_error: set[str] = set()
        self.bootstrap_issues: list[dict] = []
        self.bootstrap_issues_error = False
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/commits/",
            self._bootstrap_commit_route,
        )
        self.reader.on_get(
            f"/repos/{core_repo()}/issues",
            self._bootstrap_issues_route,
        )

    @staticmethod
    def _default_bootstrap_runs(sha: str, *, run_id: int = 10) -> dict[str, list[dict]]:
        return {
            name: [native_run(name=name, sha=sha, run_id=run_id)]
            for name in ("test", "channel-policy")
        }

    def _bootstrap_commit_route(self, path: str):
        parsed = urlparse(path)
        if parsed.path.endswith("/check-runs"):
            query = parse_qs(parsed.query)
            name = (query.get("check_name") or [""])[0]
            sha = parsed.path.split("/commits/", 1)[1].split("/", 1)[0]
            if sha in self.bootstrap_checks_error:
                raise GitHubError(500, "boom", path)
            runs_by_name = self.bootstrap_checks.get(sha, {})
            if name:
                return {"check_runs": runs_by_name.get(name, [])}
            flat = [run for runs in runs_by_name.values() for run in runs]
            return {"check_runs": flat}
        if parsed.path.endswith("/statuses"):
            sha = parsed.path.split("/commits/", 1)[1].split("/", 1)[0]
            return list(self.bootstrap_statuses.get(sha, []))
        raise GitHubError(404, f"no fake route for {path}", path)

    def _bootstrap_issues_route(self, path: str) -> list:
        if self.bootstrap_issues_error:
            raise GitHubError(403, "Resource not accessible by integration", path)
        return list(self.bootstrap_issues)

    def self_policy(self, **overrides) -> mdm.ChannelPolicy:
        values = dict(
            channel_id=POLICY_SELF_ID,
            repository=MANAGE_REPO,
            pr=POLICY_PR_NUMBER,
            head_ref=POLICY_PR_BRANCH,
            native_checks=("test",),
            allowed_paths=(
                "manual-dev-channels.yml",
                "tests/test_manual_dev_merge.py",
            ),
        )
        values.update(overrides)
        return channel(**values)

    def policy_pull(self, **overrides) -> dict:
        data = {
            "number": POLICY_PR_NUMBER,
            "state": "open",
            "draft": False,
            "title": POLICY_PR_TITLE,
            "user": {"login": mt.POLICY_PR_AUTHOR},
            "head": {
                "ref": POLICY_PR_BRANCH,
                "sha": HEAD_SHA,
                "repo": {"full_name": MANAGE_REPO},
            },
        }
        data.update(overrides)
        return data

    def setup_bootstrap(
        self,
        *,
        pull: dict | None = None,
        branch_policies: tuple[mdm.ChannelPolicy, ...] | None = None,
        main_policies: tuple[mdm.ChannelPolicy, ...] = (),
        merge_base_sha: str | None = None,
        merge_base_policies: tuple[mdm.ChannelPolicy, ...] | None = None,
        runs: list[dict] | None = None,
        check_runs: dict[str, list[dict]] | None = None,
        sha_with_checks: str = HEAD_SHA,
        statuses: list[dict] | None = None,
        issues: list[dict] | None = None,
        pr_labels: list[dict] | None = None,
    ) -> str:
        # Обычный канал в manifest: draft, чтобы ничего не диспатчилось само.
        ordinary = channel("ordinary", pr=2, head_ref="manual/ordinary")
        self.setup_channel(ordinary, draft=True)
        manifest = self.write_manifest(ordinary)
        # Check-runs policy-PR (native 'test' + channel-policy'): по умолчанию
        # success на exact head, чтобы существующие bootstrap-тесты проверяли
        # прежний путь dispatch'а.  Тесты дефера переопределяют route.
        if check_runs is not None:
            self.bootstrap_checks[sha_with_checks] = dict(check_runs)
        if statuses is not None:
            self.bootstrap_statuses[sha_with_checks] = list(statuses)
        if issues is not None:
            self.bootstrap_issues = list(issues)
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/pulls?state=open&per_page=100&page=1",
            [self.policy_pull() if pull is None else pull],
        )
        policies = (
            (self.self_policy(),) if branch_policies is None else branch_policies
        )
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml"
            f"?ref={HEAD_SHA}",
            contents_payload(policy_document(*policies)),
        )
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml?ref=main",
            contents_payload(policy_document(*main_policies)),
        )
        if merge_base_sha is not None:
            self.reader.on_get(
                f"/repos/{MANAGE_REPO}/compare/main...{HEAD_SHA}",
                {"merge_base_commit": {"sha": merge_base_sha}},
            )
            base_policies = (
                main_policies
                if merge_base_policies is None
                else merge_base_policies
            )
            self.reader.on_get(
                f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml"
                f"?ref={merge_base_sha}",
                contents_payload(policy_document(*base_policies)),
            )
        detail = {
            "number": POLICY_PR_NUMBER,
            "state": "open",
            "merged": False,
            "mergeable": True,
            "mergeable_state": "clean",
            "head": {"ref": POLICY_PR_BRANCH, "sha": HEAD_SHA},
        }
        if pr_labels is not None:
            detail["labels"] = list(pr_labels)
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/pulls/{POLICY_PR_NUMBER}",
            detail,
        )
        if runs is not None:
            self.set_runs(runs)
        return manifest

    def set_bootstrap_checks(
        self,
        *,
        check_runs: dict[str, list[dict]] | None = None,
        sha: str = HEAD_SHA,
        statuses: list[dict] | None = None,
        issues: list[dict] | None = None,
        issues_error: bool = False,
    ) -> None:
        """Содержимое route'ов check-runs/statuses/issues для bootstrap-тестов."""
        if check_runs is not None:
            self.bootstrap_checks[sha] = dict(check_runs)
        if statuses is not None:
            self.bootstrap_statuses[sha] = list(statuses)
        if issues is not None:
            self.bootstrap_issues = list(issues)
        self.bootstrap_issues_error = issues_error

    def run_bootstrap(self, manifest: str, *extra: str):
        with mock.patch.dict(
            os.environ, {mt.POLICY_PR_BOOTSTRAP_ENV: "1"}
        ):
            return self.run_cli(
                self.base_argv(manifest) + ["--apply", *extra]
            )

    def test_dispatches_once_for_branch_only_self_channel(self) -> None:
        manifest = self.setup_bootstrap()
        code, stdout, stderr = self.run_bootstrap(manifest)
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["mode"], "apply")
        self.assertTrue(plan["bootstrap"]["enabled"])
        self.assertEqual(plan["bootstrap"]["selected"]["pr"], POLICY_PR_NUMBER)
        self.assertTrue(plan["bootstrap"]["dispatched"]["dispatched"])
        self.assertEqual(len(self.app.posts), 1)
        path, data = self.app.posts[0]
        self.assertEqual(
            path,
            f"/repos/{MANAGE_REPO}/actions/workflows/"
            f"{mt.MERGER_WORKFLOW_FILE}/dispatches",
        )
        self.assertEqual(data["ref"], "main")
        self.assertEqual(
            data["inputs"],
            {
                "channel_id": POLICY_SELF_ID,
                "expected_head_sha": HEAD_SHA,
                "lane": MANAGE_REPO,
                "policy_ref": POLICY_PR_BRANCH,
            },
        )

    def test_repeat_tick_does_not_duplicate(self) -> None:
        # Персистентный DispatchRecord прошлого merger-run на exact SHA.
        manifest = self.setup_bootstrap()
        self.add_run(777, HEAD_SHA, channel_id=POLICY_SELF_ID)
        code, stdout, stderr = self.run_bootstrap(manifest)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertIsNone(plan["bootstrap"]["selected"])
        self.assertIn("DispatchRecord", json.dumps(plan["bootstrap"]))

    def test_new_head_allows_new_dispatch(self) -> None:
        manifest = self.setup_bootstrap()
        self.add_run(777, OTHER_SHA, channel_id=POLICY_SELF_ID)
        code, _stdout, stderr = self.run_bootstrap(manifest)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 1)

    def test_active_merger_run_blocks_dispatch(self) -> None:
        active = {
            "id": 888,
            "status": "in_progress",
            "conclusion": None,
            "name": (
                f"manual-dev-merge {MANAGE_REPO} {POLICY_SELF_ID} {HEAD_SHA}"
            ),
        }
        manifest = self.setup_bootstrap(runs=[active])
        code, stdout, stderr = self.run_bootstrap(manifest)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertIn("занята", plan["bootstrap"]["reason"])

    def test_paused_never_dispatches(self) -> None:
        manifest = self.setup_bootstrap()
        argv = self.base_argv(manifest) + ["--apply"]
        argv[argv.index("--pause-value") + 1] = "true"
        with mock.patch.dict(os.environ, {mt.POLICY_PR_BOOTSTRAP_ENV: "1"}):
            code, stdout, stderr = self.run_cli(argv)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        self.assertIn("HARNESS_PAUSED", json.loads(stdout)["reason"])

    def test_dry_run_plans_but_never_dispatches(self) -> None:
        manifest = self.setup_bootstrap()
        with mock.patch.dict(os.environ, {mt.POLICY_PR_BOOTSTRAP_ENV: "1"}):
            code, stdout, stderr = self.run_cli(
                self.base_argv(manifest) + ["--dry-run"]
            )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertEqual(plan["mode"], "dry_run")
        self.assertEqual(plan["bootstrap"]["selected"]["pr"], POLICY_PR_NUMBER)

    def test_flag_off_does_not_scan_policy_prs(self) -> None:
        ordinary = channel("ordinary", pr=2, head_ref="manual/ordinary")
        self.setup_channel(ordinary, draft=True)
        manifest = self.write_manifest(ordinary)
        code, _stdout, stderr = self.run_cli(
            self.base_argv(manifest) + ["--apply"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertFalse(
            [path for path in self.reader.gets if "/pulls?state=open" in path]
        )

    def test_foreign_pull_is_ignored(self) -> None:
        cases = {
            "author": {"user": {"login": "someone[bot]"}},
            "branch": {
                "head": {
                    "ref": "fix/other",
                    "sha": HEAD_SHA,
                    "repo": {"full_name": MANAGE_REPO},
                }
            },
            "title": {"title": "[auto-channel] x: policy для"},
            "other-repo": {
                "head": {
                    "ref": POLICY_PR_BRANCH,
                    "sha": HEAD_SHA,
                    "repo": {"full_name": "free-autonomy-harness/fah-shell"},
                }
            },
            "draft": {"draft": True},
        }
        for name, override in cases.items():
            with self.subTest(case=name):
                manifest = self.setup_bootstrap(
                    pull=self.policy_pull(**override)
                )
                code, stdout, stderr = self.run_bootstrap(manifest)
                self.assertEqual(code, 0, stderr)
                self.assertEqual(self.app.posts, [])
                plan = json.loads(stdout)
                self.assertEqual(plan["bootstrap"]["open_policy_prs"], [])

    def test_branch_self_channel_missing_duplicate_or_invalid_is_skipped(
        self,
    ) -> None:
        cases = {
            "missing": (),
            "duplicate": (
                self.self_policy(),
                self.self_policy(channel_id="dup-300"),
            ),
            "disabled": (self.self_policy(enabled=False),),
            "wrong-head": (self.self_policy(head_ref="fix/other"),),
            "wrong-native": (self.self_policy(native_checks=("unit",)),),
            "unrestricted-paths": (self.self_policy(allowed_paths=None),),
            "wrong-base": (self.self_policy(base_ref="dev"),),
        }
        for name, policies in cases.items():
            with self.subTest(case=name):
                manifest = self.setup_bootstrap(branch_policies=policies)
                code, stdout, stderr = self.run_bootstrap(manifest)
                self.assertEqual(code, 0, stderr)
                self.assertEqual(self.app.posts, [])
                plan = json.loads(stdout)
                self.assertIsNone(plan["bootstrap"]["selected"])
                self.assertEqual(
                    [item["pr"] for item in plan["bootstrap"]["skipped"]],
                    [POLICY_PR_NUMBER],
                )

    def test_channel_present_in_main_is_left_to_normal_path(self) -> None:
        manifest = self.setup_bootstrap(
            main_policies=(self.self_policy(),)
        )
        code, stdout, stderr = self.run_bootstrap(manifest)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertIsNone(plan["bootstrap"]["selected"])
        self.assertIn("policy main", json.dumps(plan["bootstrap"]))

    def test_stale_branch_snapshot_is_skipped(self) -> None:
        # Ветка удалила канал, существовавший на merge-base (main-only был в
        # main уже на ветвлении): merger отклонит такой policy_ref, поэтому
        # dispatch не делается -- lifecycle обновит ветку, новый head начнёт
        # заново.
        newer = channel("main-only", pr=11, head_ref="manual/main-only")
        manifest = self.setup_bootstrap(
            main_policies=(newer,),
            merge_base_sha=BASE_SHA,
            merge_base_policies=(newer,),
        )
        code, stdout, stderr = self.run_bootstrap(manifest)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertIsNone(plan["bootstrap"]["selected"])
        skipped = plan["bootstrap"]["skipped"]
        self.assertEqual([item["pr"] for item in skipped], [POLICY_PR_NUMBER])
        self.assertIn("main-only", skipped[0]["reason"])
        self.assertIn("отсутствует", skipped[0]["reason"])
        self.assertIn("расходится с main", skipped[0]["reason"])
        compare_gets = [
            path for path in self.reader.gets if "/compare/" in path
        ]
        self.assertEqual(
            compare_gets, [f"/repos/{MANAGE_REPO}/compare/main...{HEAD_SHA}"]
        )

    def test_older_base_missing_new_main_channel_dispatches(self) -> None:
        # Канал добавлен в main уже ПОСЛЕ ответвления ветки (на merge-base
        # его нет): ветка его не трогала, merger пропустит его так же, как
        # train -- dispatch разрешён.
        newer = channel("main-only", pr=11, head_ref="manual/main-only")
        manifest = self.setup_bootstrap(
            main_policies=(newer,),
            merge_base_sha=BASE_SHA,
            merge_base_policies=(self.self_policy(),),
        )
        code, stdout, stderr = self.run_bootstrap(manifest)
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["bootstrap"]["skipped"], [])
        self.assertEqual(plan["bootstrap"]["selected"]["pr"], POLICY_PR_NUMBER)
        self.assertTrue(plan["bootstrap"]["dispatched"]["dispatched"])
        self.assertEqual(len(self.app.posts), 1)
        # merge-base перечитан и на pre-dispatch recheck (TOCTOU): оба
        # вызова -- один и тот же exact-SHA compare.
        compare_gets = [
            path for path in self.reader.gets if "/compare/" in path
        ]
        self.assertTrue(compare_gets)
        self.assertEqual(
            set(compare_gets),
            {f"/repos/{MANAGE_REPO}/compare/main...{HEAD_SHA}"},
        )

    def test_consistent_branch_makes_no_compare_calls(self) -> None:
        ordinary = channel("main-channel", pr=12, head_ref="manual/main-channel")
        manifest = self.setup_bootstrap(
            branch_policies=(self.self_policy(), ordinary),
            main_policies=(ordinary,),
        )
        code, _stdout, stderr = self.run_bootstrap(manifest)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.app.posts), 1)
        self.assertFalse(
            [path for path in self.reader.gets if "/compare/" in path]
        )

    def test_compare_error_skips_fail_closed(self) -> None:
        # Compare API недоступен -> merge-base не проверить: missing-канал
        # считается расхождением (fail-closed), dispatch не делается и
        # исключение наружу не выходит.
        newer = channel("main-only", pr=11, head_ref="manual/main-only")
        manifest = self.setup_bootstrap(main_policies=(newer,))
        code, stdout, stderr = self.run_bootstrap(manifest)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertIsNone(plan["bootstrap"]["selected"])
        skipped = plan["bootstrap"]["skipped"]
        self.assertEqual([item["pr"] for item in skipped], [POLICY_PR_NUMBER])
        self.assertIn("main-only", skipped[0]["reason"])
        self.assertIn("merge-base", skipped[0]["reason"])
        self.assertIn("расходится с main", skipped[0]["reason"])

    def test_branch_consistent_with_main_dispatches(self) -> None:
        # Ветка содержит все main-записи без изменений (плюс свои новые):
        # merger сможет провалидировать policy_ref -- dispatch разрешён.
        ordinary = channel("main-channel", pr=12, head_ref="manual/main-channel")
        manifest = self.setup_bootstrap(
            branch_policies=(self.self_policy(), ordinary),
            main_policies=(ordinary,),
        )
        code, stdout, stderr = self.run_bootstrap(manifest)
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["bootstrap"]["skipped"], [])
        self.assertEqual(plan["bootstrap"]["selected"]["pr"], POLICY_PR_NUMBER)
        self.assertTrue(plan["bootstrap"]["dispatched"]["dispatched"])
        self.assertEqual(len(self.app.posts), 1)

    def test_stale_policy_pr_does_not_block_fresh_one(self) -> None:
        # Устаревший policy-PR не занимает bootstrap-слот: он пропускается с
        # причиной, а свежий PR (ветка содержит актуальный main) диспатчится.
        # Иначе один старый снимок вечно блокировал бы очередь.
        fresh_sha = OTHER_SHA
        fresh_branch = "auto/channel/fah-shell-78-def456"
        fresh_title = (
            "[auto-channel] fah-shell-78: policy для "
            "free-autonomy-harness/fah-shell#78"
        )
        stale_pull = self.policy_pull()
        fresh_pull = self.policy_pull(
            number=301,
            title=fresh_title,
            head={
                "ref": fresh_branch,
                "sha": fresh_sha,
                "repo": {"full_name": MANAGE_REPO},
            },
        )
        fresh_self = self.self_policy(
            channel_id="fah-manage-settings-301", pr=301, head_ref=fresh_branch
        )
        main_only = channel("main-only", pr=11, head_ref="manual/main-only")
        ordinary = channel("ordinary", pr=2, head_ref="manual/ordinary")
        self.setup_channel(ordinary, draft=True)
        manifest = self.write_manifest(ordinary)
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/pulls?state=open&per_page=100&page=1",
            [stale_pull, fresh_pull],
        )
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml"
            f"?ref={HEAD_SHA}",
            contents_payload(policy_document(self.self_policy())),
        )
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml"
            f"?ref={fresh_sha}",
            contents_payload(policy_document(fresh_self, main_only)),
        )
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml?ref=main",
            contents_payload(policy_document(main_only)),
        )
        # Stale PR удалил канал, существовавший на merge-base его ветки.
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/compare/main...{HEAD_SHA}",
            {"merge_base_commit": {"sha": BASE_SHA}},
        )
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml"
            f"?ref={BASE_SHA}",
            contents_payload(policy_document(main_only)),
        )
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/pulls/301",
            {
                "number": 301,
                "state": "open",
                "merged": False,
                "mergeable": True,
                "mergeable_state": "clean",
                "head": {"ref": fresh_branch, "sha": fresh_sha},
            },
        )
        code, stdout, stderr = self.run_bootstrap(manifest)
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(
            [item["pr"] for item in plan["bootstrap"]["skipped"]],
            [POLICY_PR_NUMBER],
        )
        self.assertEqual(plan["bootstrap"]["selected"]["pr"], 301)
        self.assertEqual(
            plan["bootstrap"]["selected"]["channel_id"],
            "fah-manage-settings-301",
        )
        self.assertTrue(plan["bootstrap"]["dispatched"]["dispatched"])
        self.assertEqual(len(self.app.posts), 1)
        self.assertEqual(
            self.app.posts[0][1]["inputs"]["policy_ref"], fresh_branch
        )


    def test_unconfirmed_policy_pr_does_not_block_fresh_one(self) -> None:
        # Live-кейс 31.12: policy-PR с harness:unconfirmed оставался ПЕРВЫМ
        # в очереди bootstrap; каждый тик выбирал его, TOCTOU cancell'ил
        # dispatch, и свежие policy-PR не доходили. Выбор обязан пропускать
        # помеченные PR на этапе Плана (skip с причиной), а не тратить цикл.
        fresh_sha = OTHER_SHA
        fresh_branch = "auto/channel/fah-shell-78-def456"
        fresh_title = (
            "[auto-channel] fah-shell-78: policy для "
            "free-autonomy-harness/fah-shell#78"
        )
        labeled_pull = self.policy_pull(
            labels=[{"name": mdm.DEFAULT_PR_UNCONFIRMED_LABEL}]
        )
        fresh_pull = self.policy_pull(
            number=301,
            title=fresh_title,
            head={
                "ref": fresh_branch,
                "sha": fresh_sha,
                "repo": {"full_name": MANAGE_REPO},
            },
        )
        fresh_self = self.self_policy(
            channel_id="fah-manage-settings-301", pr=301, head_ref=fresh_branch
        )
        ordinary = channel("ordinary", pr=2, head_ref="manual/ordinary")
        self.setup_channel(ordinary, draft=True)
        manifest = self.write_manifest(ordinary)
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/pulls?state=open&per_page=100&page=1",
            [labeled_pull, fresh_pull],
        )
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml"
            f"?ref={HEAD_SHA}",
            contents_payload(policy_document(self.self_policy())),
        )
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml"
            f"?ref={fresh_sha}",
            contents_payload(policy_document(fresh_self)),
        )
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml?ref=main",
            contents_payload(policy_document()),
        )
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/pulls/301",
            {
                "number": 301,
                "state": "open",
                "merged": False,
                "mergeable": True,
                "mergeable_state": "clean",
                "head": {"ref": fresh_branch, "sha": fresh_sha},
            },
        )
        code, stdout, stderr = self.run_bootstrap(manifest)
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        skipped = plan["bootstrap"]["skipped"]
        self.assertEqual([item["pr"] for item in skipped], [POLICY_PR_NUMBER])
        self.assertIn("unconfirmed", skipped[0]["reason"])
        self.assertEqual(plan["bootstrap"]["selected"]["pr"], 301)
        self.assertTrue(plan["bootstrap"]["dispatched"]["dispatched"])
        self.assertEqual(len(self.app.posts), 1)


    def set_policy_pr_mergeability(
        self, state: str | None, *, mergeable: bool | None = True
    ) -> None:
        payload = {
            "number": POLICY_PR_NUMBER,
            "state": "open",
            "merged": False,
            "head": {"ref": POLICY_PR_BRANCH, "sha": HEAD_SHA},
        }
        if state is not None:
            payload["mergeable_state"] = state
        if mergeable is not None:
            payload["mergeable"] = mergeable
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/pulls/{POLICY_PR_NUMBER}", payload
        )

    def test_dirty_policy_pr_defers_without_dispatch(self) -> None:
        # Транзиентный dirty после force-push rebuild ветки: merger упал бы
        # мгновенно в «PR не mergeable» -> unconfirmed issue.  Bootstrap
        # откладывает dispatch на следующий тик с явной причиной.
        manifest = self.setup_bootstrap()
        self.set_policy_pr_mergeability("dirty", mergeable=False)
        code, stdout, stderr = self.run_bootstrap(manifest)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertIsNone(plan["bootstrap"]["selected"])
        self.assertIsNone(plan["bootstrap"]["dispatched"])
        skipped = plan["bootstrap"]["skipped"]
        self.assertEqual([item["pr"] for item in skipped], [POLICY_PR_NUMBER])
        self.assertIn("mergeable_state=dirty", skipped[0]["reason"])
        self.assertIn("отложен", skipped[0]["reason"])

    def test_unknown_or_missing_policy_pr_defers_without_dispatch(self) -> None:
        for state, mergeable in (
            ("unknown", True),
            ("unknown", None),
            ("", True),
            (None, None),
        ):
            with self.subTest(state=state, mergeable=mergeable):
                manifest = self.setup_bootstrap()
                self.set_policy_pr_mergeability(state, mergeable=mergeable)
                code, stdout, stderr = self.run_bootstrap(manifest)
                self.assertEqual(code, 0, stderr)
                self.assertEqual(self.app.posts, [])
                plan = json.loads(stdout)
                self.assertIsNone(plan["bootstrap"]["selected"])
                plan_skipped = plan["bootstrap"]["skipped"]
                self.assertEqual(
                    [item["pr"] for item in plan_skipped], [POLICY_PR_NUMBER]
                )
                self.assertIn("mergeable_state=", plan_skipped[0]["reason"])
                self.assertIn("отложен", plan_skipped[0]["reason"])

    def test_blocked_policy_pr_behaviour_unchanged(self) -> None:
        manifest = self.setup_bootstrap()
        self.set_policy_pr_mergeability("blocked")
        code, stdout, stderr = self.run_bootstrap(manifest)
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["bootstrap"]["selected"]["pr"], POLICY_PR_NUMBER)
        self.assertEqual(len(self.app.posts), 1)

    def test_dirty_first_policy_pr_defers_not_blocks_clean_second(self) -> None:
        fresh_sha = OTHER_SHA
        fresh_branch = "auto/channel/fah-shell-78-def456"
        fresh_title = (
            "[auto-channel] fah-shell-78: policy для "
            "free-autonomy-harness/fah-shell#78"
        )
        dirty_pull = self.policy_pull(mergeable_state="dirty", mergeable=False)
        fresh_pull = self.policy_pull(
            number=301,
            title=fresh_title,
            mergeable_state="clean",
            mergeable=True,
            head={
                "ref": fresh_branch,
                "sha": fresh_sha,
                "repo": {"full_name": MANAGE_REPO},
            },
        )
        fresh_self = self.self_policy(
            channel_id="fah-manage-settings-301", pr=301, head_ref=fresh_branch
        )
        ordinary = channel("ordinary", pr=2, head_ref="manual/ordinary")
        self.setup_channel(ordinary, draft=True)
        manifest = self.write_manifest(ordinary)
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/pulls?state=open&per_page=100&page=1",
            [dirty_pull, fresh_pull],
        )
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml"
            f"?ref={HEAD_SHA}",
            contents_payload(policy_document(self.self_policy())),
        )
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml"
            f"?ref={fresh_sha}",
            contents_payload(policy_document(fresh_self)),
        )
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/contents/manual-dev-channels.yml?ref=main",
            contents_payload(policy_document()),
        )
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/pulls/{POLICY_PR_NUMBER}",
            {
                "number": POLICY_PR_NUMBER,
                "state": "open",
                "merged": False,
                "mergeable": False,
                "mergeable_state": "dirty",
                "head": {"ref": POLICY_PR_BRANCH, "sha": HEAD_SHA},
            },
        )
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/pulls/301",
            {
                "number": 301,
                "state": "open",
                "merged": False,
                "mergeable": True,
                "mergeable_state": "clean",
                "head": {"ref": fresh_branch, "sha": fresh_sha},
            },
        )
        code, stdout, stderr = self.run_bootstrap(manifest)
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        skipped = plan["bootstrap"]["skipped"]
        self.assertEqual([item["pr"] for item in skipped], [POLICY_PR_NUMBER])
        self.assertIn("mergeable_state=dirty", skipped[0]["reason"])
        self.assertEqual(plan["bootstrap"]["selected"]["pr"], 301)
        self.assertTrue(plan["bootstrap"]["dispatched"]["dispatched"])
        self.assertEqual(len(self.app.posts), 1)

    def _set_policy_checks(self, **runs_by_name) -> None:
        self.set_bootstrap_checks(
            check_runs={name: list(runs) for name, runs in runs_by_name.items()}
        )

    def test_pending_required_check_defers_without_dispatch(self) -> None:
        # Live-кейс: после force-push rebuild policy-PR head native check
        # 'test' ещё in_progress/отсутствует -- merger мгновенно упал бы в
        # «native check 'test' неуспешен (in_progress/none)» и downstream
        # завёл unconfirmed issue.  Bootstrap откладывает dispatch на
        # следующий тик, не тратя merger-слот.
        for state in ("queued", "in_progress", "pending"):
            with self.subTest(state=state):
                manifest = self.setup_bootstrap()
                self._set_policy_checks(
                    **{
                        "test": [
                            native_run(
                                name="test", status="in_progress", conclusion=""
                            )
                        ],
                        "channel-policy": [
                            native_run(
                                name="channel-policy",
                                status="completed",
                                run_id=12,
                            )
                        ],
                    }
                )
                code, stdout, stderr = self.run_bootstrap(manifest)
                self.assertEqual(code, 0, stderr)
                self.assertEqual(self.app.posts, [])
                plan = json.loads(stdout)
                self.assertIsNone(plan["bootstrap"]["selected"])
                self.assertIsNone(plan["bootstrap"]["dispatched"])
                skipped = plan["bootstrap"]["skipped"]
                self.assertEqual([item["pr"] for item in skipped], [POLICY_PR_NUMBER])
                self.assertIn("test (in_progress)", skipped[0]["reason"])
                self.assertIn("отложен", skipped[0]["reason"])

    def test_failure_or_missing_required_check_defers_without_dispatch(self) -> None:
        cases = {
            "failure": (
                {
                    "test": [native_run(name="test", conclusion="failure")],
                    "channel-policy": [
                        native_run(name="channel-policy", run_id=12)
                    ],
                },
                "test (failure)",
            ),
            "missing": (
                {
                    "channel-policy": [
                        native_run(name="channel-policy", run_id=12)
                    ],
                },
                "test (missing)",
            ),
            "empty": ({}, "test (missing)"),
        }
        for name, (runs, needle) in cases.items():
            with self.subTest(case=name):
                manifest = self.setup_bootstrap()
                self._set_policy_checks(**runs)
                code, stdout, stderr = self.run_bootstrap(manifest)
                self.assertEqual(code, 0, stderr)
                self.assertEqual(self.app.posts, [])
                plan = json.loads(stdout)
                self.assertIsNone(plan["bootstrap"]["selected"])
                skipped = plan["bootstrap"]["skipped"]
                self.assertEqual([item["pr"] for item in skipped], [POLICY_PR_NUMBER])
                self.assertIn(needle, skipped[0]["reason"])
                self.assertIn("отложен", skipped[0]["reason"])

    def _set_protection(self, contexts: list[str]) -> None:
        payload = {"contexts": contexts}
        self.protector.on_get(
            f"/repos/{MANAGE_REPO}/branches/main/protection/required_status_checks",
            payload,
        )

    def test_second_protection_required_check_not_success_defers(self) -> None:
        # Required-контексты берутся из того же источника, что у branch
        # protection-гейтов: 'test' success не достаточен, пока второй
        # обязательный контекст ('channel-policy') не success.
        manifest = self.setup_bootstrap()
        self._set_protection(["test", "channel-policy"])
        self._set_policy_checks(
            test=[native_run(name="test")],
            **{
                "channel-policy": [
                    native_run(name="channel-policy", conclusion="failure", run_id=12)
                ]
            },
        )
        code, stdout, stderr = self.run_bootstrap(manifest)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        skipped = plan["bootstrap"]["skipped"]
        self.assertEqual([item["pr"] for item in skipped], [POLICY_PR_NUMBER])
        self.assertIn("channel-policy (failure)", skipped[0]["reason"])

    def test_commit_status_required_context_fallback(self) -> None:
        # Если required-контекст приходит commit-status'ом (не check-run'ом),
        # bootstrap проверяет его тем же fail-closed правилом.
        manifest = self.setup_bootstrap()
        self._set_protection(["test", "harness/verify"])
        self.set_bootstrap_checks(
            check_runs={"test": [native_run(name="test")]},
            statuses=[{"context": "harness/verify", "state": "pending"}],
        )
        code, stdout, stderr = self.run_bootstrap(manifest)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        skipped = plan["bootstrap"]["skipped"]
        self.assertEqual([item["pr"] for item in skipped], [POLICY_PR_NUMBER])
        self.assertIn("harness/verify (pending)", skipped[0]["reason"])

    def test_checks_unreadable_defers_fail_closed(self) -> None:
        manifest = self.setup_bootstrap()
        self.bootstrap_checks_error.add(HEAD_SHA)
        code, stdout, stderr = self.run_bootstrap(manifest)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertIsNone(plan["bootstrap"]["selected"])
        self.assertIn("check-runs", plan["bootstrap"]["skipped"][0]["reason"])

    def test_mergeable_dirty_defer_precedes_checks_defer(self) -> None:
        # Порядок гейтов: dirty mergeable_state отсекает PR раньше проверки
        # required checks (та же причина, что и в racefix #788).
        manifest = self.setup_bootstrap()
        self.set_policy_pr_mergeability("dirty", mergeable=False)
        self._set_policy_checks(
            test=[native_run(name="test", status="in_progress", conclusion="")]
        )
        code, stdout, stderr = self.run_bootstrap(manifest)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        skipped = plan["bootstrap"]["skipped"]
        self.assertEqual([item["pr"] for item in skipped], [POLICY_PR_NUMBER])
        self.assertIn("mergeable_state=dirty", skipped[0]["reason"])
        self.assertNotIn("required checks", skipped[0]["reason"])
        # Проверка required checks после dirty-дефера не делается вовсе.
        self.assertFalse(
            [
                path
                for path in self.reader.gets
                if "/commits/" in path and "check-runs" in path
            ]
        )

    def _confirmed_issue(self, **overrides) -> dict:
        body = (
            "Unconfirmed merge failure.\n"
            f"<!-- unconfirmed:{MANAGE_REPO}#{POLICY_PR_NUMBER}:"
            f"{HEAD_SHA}:infra -->\n"
        )
        data = {
            "number": 542,
            "state": "open",
            "labels": [{"name": "confirmed"}, {"name": "harness:task"}],
            "body": body,
        }
        data.update(overrides)
        return data

    def test_confirmed_issue_unblocks_label_skip(self) -> None:
        # PR с harness:unconfirmed, но в fah-core есть open confirmed issue на
        # exact PR/head: bootstrap не скипает по лейблу PR и идёт к defers/
        # dispatch (лейблы PR не мутируются).
        pull = self.policy_pull(
            labels=[{"name": mdm.DEFAULT_PR_UNCONFIRMED_LABEL}]
        )
        manifest = self.setup_bootstrap(
            pull=pull, issues=[self._confirmed_issue()]
        )
        code, stdout, stderr = self.run_bootstrap(manifest)
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["bootstrap"]["selected"]["pr"], POLICY_PR_NUMBER)
        self.assertEqual(len(plan["bootstrap"]["unconfirmed_confirmed"]), 1)
        self.assertTrue(plan["bootstrap"]["dispatched"]["dispatched"])
        self.assertEqual(len(self.app.posts), 1)
        self.assertEqual(self.app.posts[0][1]["inputs"]["policy_ref"], POLICY_PR_BRANCH)

    def test_confirmed_issue_live_recheck_allows_labeled_pr(self) -> None:
        # Живой кейс 02.01 (run 53256227643): bootstrap выбрал #790 после
        # unblock, но TOCTOU-перепроверка перед POST отменила dispatch по
        # лейблу harness:unconfirmed.  Для bootstrap с подтверждённым
        # confirmed-ишью лейбл не отмена: подтверждение перепроверено живым
        # чтением issues -> dispatch проходит.
        pull = self.policy_pull(
            labels=[{"name": mdm.DEFAULT_PR_UNCONFIRMED_LABEL}]
        )
        manifest = self.setup_bootstrap(
            pull=pull,
            issues=[self._confirmed_issue()],
            pr_labels=[{"name": mdm.DEFAULT_PR_UNCONFIRMED_LABEL}],
        )
        code, stdout, stderr = self.run_bootstrap(manifest)
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["bootstrap"]["selected"]["pr"], POLICY_PR_NUMBER)
        self.assertTrue(plan["bootstrap"]["dispatched"]["dispatched"])
        self.assertEqual(len(self.app.posts), 1)

    def test_confirmed_issue_live_recheck_cancels_when_gone(self) -> None:
        # Fail-closed: если между выбором и POST confirmed-ишью пропал
        # (закрыт/снят лейбл), живая перепроверка отменяет dispatch по
        # лейблу, как и раньше.
        labeled_pull = self.policy_pull(
            labels=[{"name": mdm.DEFAULT_PR_UNCONFIRMED_LABEL}]
        )
        manifest = self.setup_bootstrap(
            pull=labeled_pull,
            issues=[self._confirmed_issue()],
            pr_labels=[{"name": mdm.DEFAULT_PR_UNCONFIRMED_LABEL}],
        )
        # После выбора список confirmed-ишью пуст (живое чтение перед POST):
        # первый GET (выбор) видит confirmed-ишью, второй (TOCTOU) -- уже нет.
        seen = {"count": 0}

        def issue_route_then_empty(path: str):
            seen["count"] += 1
            if seen["count"] == 1:
                return list(self.bootstrap_issues)
            return []

        self.reader.on_get(f"/repos/{core_repo()}/issues", issue_route_then_empty)
        code, stdout, stderr = self.run_bootstrap(manifest)
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertTrue(plan["bootstrap"]["dispatched"]["cancelled"])
        self.assertFalse(plan["bootstrap"]["dispatched"]["dispatched"])
        self.assertIn("TOCTOU", plan["bootstrap"]["dispatched"]["reason"])
        self.assertEqual(self.app.posts, [])

    def test_confirmed_issue_with_stale_marker_head_unblocks(self) -> None:
        # Живой факт 02.01: lifecycle force-push'ит policy-PR постоянно, и у
        # всех open confirmed-ишью маркер на старом head. Ревьюер подтверждает
        # класс сбоя контура (issue open + confirmed), а не коммит -- unblock
        # обязан работать при marker_head != live head; в reason видны оба.
        pull = self.policy_pull(
            labels=[{"name": mdm.DEFAULT_PR_UNCONFIRMED_LABEL}]
        )
        stale_marker = (
            f"<!-- unconfirmed:{MANAGE_REPO}#{POLICY_PR_NUMBER}:"
            f"{OTHER_SHA}:infra -->"
        )
        manifest = self.setup_bootstrap(
            pull=pull,
            issues=[self._confirmed_issue(number=533, body=stale_marker)],
        )
        self._set_policy_checks(
            test=[native_run(name="test")],
            **{"channel-policy": [native_run(name="channel-policy", run_id=12)]},
        )
        code, stdout, stderr = self.run_bootstrap(manifest)
        self.assertEqual(code, 0, stderr)
        plan = json.loads(stdout)
        self.assertEqual(plan["bootstrap"]["selected"]["pr"], POLICY_PR_NUMBER)
        self.assertTrue(plan["bootstrap"]["dispatched"]["dispatched"])
        confirmed = plan["bootstrap"]["unconfirmed_confirmed"]
        self.assertEqual(len(confirmed), 1)
        reason = confirmed[0]["reason"]
        self.assertIn("#533", reason)
        self.assertIn(f"PR#{POLICY_PR_NUMBER}", reason)
        self.assertIn(f"marker={OTHER_SHA[:8]}", reason)
        self.assertIn(f"live={HEAD_SHA[:8]}", reason)
        self.assertIn("class=infra", reason)
        self.assertEqual(len(self.app.posts), 1)

    def test_confirmed_issue_unblock_still_defers_on_pending_checks(self) -> None:
        # Confirmed-issue снимает только label-skip; mergeable/checks деферы
        # продолжают действовать (fail-closed).
        pull = self.policy_pull(
            labels=[{"name": mdm.DEFAULT_PR_UNCONFIRMED_LABEL}]
        )
        manifest = self.setup_bootstrap(
            pull=pull, issues=[self._confirmed_issue()]
        )
        self._set_policy_checks(
            test=[native_run(name="test", status="in_progress", conclusion="")]
        )
        code, stdout, stderr = self.run_bootstrap(manifest)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertIsNone(plan["bootstrap"]["selected"])
        skipped = plan["bootstrap"]["skipped"]
        self.assertEqual([item["pr"] for item in skipped], [POLICY_PR_NUMBER])
        self.assertIn("required checks", skipped[0]["reason"])

    def test_unconfirmed_issue_does_not_unblock_label_skip(self) -> None:
        # Issue без лейбла confirmed (ещё open unconfirmed), чужой PR/репо,
        # закрытый или с битым маркером не снимает skip по лейблу PR --
        # поведение как раньше (fail-closed).
        cases = {
            "no-confirmed-label": self._confirmed_issue(
                labels=[{"name": "unconfirmed"}]
            ),
            "other-pr": self._confirmed_issue(
                body=(
                    f"<!-- unconfirmed:{MANAGE_REPO}#999:{HEAD_SHA}:infra -->"
                )
            ),
            "other-repo": self._confirmed_issue(
                body=(
                    "<!-- unconfirmed:"
                    f"free-autonomy-harness/fah-shell#{POLICY_PR_NUMBER}:"
                    f"{HEAD_SHA}:infra -->"
                )
            ),
            "closed": self._confirmed_issue(state="closed"),
            "bad-marker": self._confirmed_issue(body="<!-- unconfirmed:bad -->"),
            "empty-class": self._confirmed_issue(
                body=(
                    f"<!-- unconfirmed:{MANAGE_REPO}#{POLICY_PR_NUMBER}:"
                    f"{HEAD_SHA}: -->"
                )
            ),
        }
        for name, issue in cases.items():
            with self.subTest(case=name):
                pull = self.policy_pull(
                    labels=[{"name": mdm.DEFAULT_PR_UNCONFIRMED_LABEL}]
                )
                manifest = self.setup_bootstrap(pull=pull, issues=[issue])
                code, stdout, stderr = self.run_bootstrap(manifest)
                self.assertEqual(code, 0, stderr)
                self.assertEqual(self.app.posts, [])
                plan = json.loads(stdout)
                self.assertIsNone(plan["bootstrap"]["selected"])
                skipped = plan["bootstrap"]["skipped"]
                self.assertEqual([item["pr"] for item in skipped], [POLICY_PR_NUMBER])
                self.assertIn("unconfirmed", skipped[0]["reason"])

    def test_confirmed_issue_lookup_failure_keeps_label_skip(self) -> None:
        # Ошибка чтения issue (403/404 чужого репо, неожиданный payload) ->
        # прежний skip по лейблу (fail-closed).
        pull = self.policy_pull(
            labels=[{"name": mdm.DEFAULT_PR_UNCONFIRMED_LABEL}]
        )
        for mode in ("error", "non-list"):
            with self.subTest(mode=mode):
                manifest = self.setup_bootstrap(pull=pull)
                if mode == "error":
                    self.set_bootstrap_checks(issues_error=True)
                else:
                    self.reader.on_get(
                        f"/repos/{core_repo()}/issues", {"message": "nope"}
                    )
                code, stdout, stderr = self.run_bootstrap(manifest)
                self.assertEqual(code, 0, stderr)
                self.assertEqual(self.app.posts, [])
                plan = json.loads(stdout)
                self.assertIsNone(plan["bootstrap"]["selected"])
                skipped = plan["bootstrap"]["skipped"]
                self.assertEqual([item["pr"] for item in skipped], [POLICY_PR_NUMBER])
                self.assertIn("unconfirmed", skipped[0]["reason"])
                self.assertIn("fail-closed", skipped[0]["reason"])


# -------------------------------------------------------------------- yaml
class UnconfirmedLabelSkipTest(MergeTrainTestCase):
    """План 1.2: PR с unconfirmed-лейблом снимается с очереди НЕ терминально."""

    def test_labeled_pr_is_skipped_non_terminal(self) -> None:
        policy = channel()
        self.setup_channel(
            policy, labels=[{"name": mdm.DEFAULT_PR_UNCONFIRMED_LABEL}]
        )
        decision = self.evaluate(policy)
        self.assertFalse(decision.dispatch)
        self.assertEqual(decision.action, "skip")
        self.assertFalse(decision.terminal)
        self.assertIn(mdm.DEFAULT_PR_UNCONFIRMED_LABEL, decision.reason)
        self.assertIn("отложен", decision.reason)

    def test_unlabeled_pr_still_dispatches(self) -> None:
        policy = channel()
        self.setup_channel(policy, labels=[{"name": "harness:task"}])
        decision = self.evaluate(policy)
        self.assertTrue(decision.dispatch)

    def test_labeled_pr_blocks_reject_review_fix_dispatch(self) -> None:
        # Cached reject тоже не диспатчит merger, пока висит лейбл.
        policy = channel()
        self.setup_channel(
            policy,
            review_runs=[review_run()],
            labels=[{"name": mdm.DEFAULT_PR_UNCONFIRMED_LABEL}],
        )
        decision = self.evaluate(policy)
        self.assertFalse(decision.dispatch)
        self.assertFalse(decision.terminal)

    def test_labeled_pr_not_dispatched_via_cli_apply(self) -> None:
        policy = channel()
        self.setup_channel(
            policy, labels=[{"name": mdm.DEFAULT_PR_UNCONFIRMED_LABEL}]
        )
        manifest = self.write_manifest(policy)
        code, stdout, _ = self.run_cli(self.base_argv(manifest) + ["--apply"])
        self.assertEqual(code, 0)
        self.assertEqual(self.app.posts, [])
        plan = json.loads(stdout)
        self.assertEqual(plan["selected"], [])
        decision = next(
            d for d in plan["decisions"] if d["channel_id"] == policy.channel_id
        )
        self.assertIn(mdm.DEFAULT_PR_UNCONFIRMED_LABEL, decision["reason"])

    def test_custom_label_from_env_is_respected(self) -> None:
        policy = channel()
        self.setup_channel(policy, labels=[{"name": "custom:hold"}])
        with mock.patch.dict(
            os.environ, {mdm.PR_UNCONFIRMED_LABEL_ENV: "custom:hold"}
        ):
            decision = self.evaluate(policy)
        self.assertFalse(decision.dispatch)
        self.assertIn("custom:hold", decision.reason)

    def test_broken_labels_shape_is_fail_closed_non_terminal(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        base_pr = pr_payload(policy, changed_files=1)
        base_pr["labels"] = "broken"
        self.reader.on_get(
            f"/repos/{policy.repository}/pulls/{policy.pr}", base_pr
        )
        decision = self.evaluate(policy)
        self.assertFalse(decision.dispatch)
        self.assertFalse(decision.terminal)
        self.assertIn("labels", decision.reason)

    def test_deferred_run_from_history_is_not_a_spent_attempt(self) -> None:
        policy = channel()
        self.setup_channel(policy)
        artifact_url = (
            f"https://api.github.com/repos/{MANAGE_REPO}/actions/artifacts/940/zip"
        )
        self.reader.on_get(
            f"/repos/{MANAGE_REPO}/actions/runs/940/artifacts",
            {
                "artifacts": [
                    {
                        "name": mt.RESULT_ARTIFACT,
                        "expired": False,
                        "archive_download_url": artifact_url,
                    }
                ]
            },
        )
        self.reader.downloads[artifact_url] = artifact_zip(
            {
                "expected_head_sha": HEAD_SHA,
                "merged": False,
                "deferred": True,
                "channel_id": policy.channel_id,
                "pr": policy.pr,
            }
        )
        self.set_runs(
            [
                {
                    "id": 940,
                    "status": "completed",
                    "conclusion": "failure",
                    "event": "workflow_dispatch",
                }
            ]
        )
        decision = self.evaluate(policy, runs=self._runs_payload())
        self.assertTrue(decision.dispatch)


class WorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8")) or {}
        self.on = self.doc.get(True, self.doc.get("on")) or {}

    def test_triggers(self) -> None:
        event = self.on.get("workflow_run") or {}
        self.assertEqual(
            event.get("workflows"), ["manage / manual-dev-merge", "ci"]
        )
        self.assertEqual(event.get("types"), ["completed"])
        dispatch = self.on.get("workflow_dispatch") or {}
        dry_run = (dispatch.get("inputs") or {}).get("dry_run") or {}
        self.assertEqual(dry_run.get("default"), "true")
        self.assertEqual(dry_run.get("type"), "choice")
        self.assertEqual(dry_run.get("options"), ["true", "false"])
        self.assertIn("schedule", self.on)
        self.assertEqual(self.on["schedule"][0]["cron"], "*/15 * * * *")

    def test_concurrency_and_permissions(self) -> None:
        self.assertEqual(self.doc["concurrency"]["group"], "manage-merge-train")
        # false намеренно: heartbeat-события (ci/schedule) не должны отменять
        # идущий train (self-retry до ~900s); GitHub держит один pending-run.
        self.assertFalse(self.doc["concurrency"]["cancel-in-progress"])
        # Точный контракт: GITHUB_TOKEN читает ровно то, что нужно train'у,
        # и ничего не пишет; administration (branch protection) не запрошена.
        self.assertEqual(
            self.doc["permissions"],
            {
                "contents": "read",
                "pull-requests": "read",
                "checks": "read",
                "statuses": "read",
                "actions": "read",
                "issues": "read",
            },
        )
        job = self.doc["jobs"]["train"]
        self.assertEqual(job["timeout-minutes"], 30)

    def test_event_and_schedule_apply_manual_defaults_to_dry_run(self) -> None:
        script = "\n".join(
            str(step.get("run") or "")
            for step in self.doc["jobs"]["train"]["steps"]
        )
        self.assertIn("workflow_run|schedule)", script)
        self.assertIn("args+=(--apply)", script)
        self.assertIn('DRY_RUN_INPUT:-true}', script)
        self.assertIn("args+=(--dry-run)", script)

    def test_repository_dispatch_producer_complete_is_classified_by_script(
        self,
    ) -> None:
        # PR-W1: триггер объявлен, но режим не форсируется workflow'ом:
        # валидный producer-complete -> apply, прочее -> dry_run решает
        # merge_train.py. Поля события в run: не интерполируются (STOP-4).
        dispatch = self.on.get("repository_dispatch") or {}
        self.assertEqual(dispatch.get("types"), ["producer-complete"])
        script = "\n".join(
            str(step.get("run") or "")
            for step in self.doc["jobs"]["train"]["steps"]
        )
        self.assertIn("repository_dispatch)", script)
        block = script.split("repository_dispatch)", 1)[1].split(";;", 1)[0]
        self.assertNotIn("--dry-run", block)
        self.assertNotIn("--apply", block)
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertNotIn("client_payload", text)
        self.assertNotIn("github.event.action", text)

    def test_workflow_run_does_not_watch_itself(self) -> None:
        workflows = (self.on.get("workflow_run") or {}).get("workflows") or []
        self.assertNotIn("manage / merge-train", workflows)

    def test_ci_heartbeat_matches_real_workflow_name(self) -> None:
        # workflow_run фильтрует по name workflow'а: если ci.yml переименуют,
        # триггер молча перестанет срабатывать. Держим список и файл вместе.
        workflows = (self.on.get("workflow_run") or {}).get("workflows") or []
        self.assertIn(mt.CI_WORKFLOW_NAME, workflows)
        ci_doc = yaml.safe_load(
            (ROOT / ".github" / "workflows" / mt.CI_WORKFLOW_FILE).read_text(
                encoding="utf-8"
            )
        ) or {}
        self.assertEqual(ci_doc.get("name"), mt.CI_WORKFLOW_NAME)

    def test_workflow_dispatch_pinned_to_default_branch(self) -> None:
        job = self.doc["jobs"]["train"]
        # Guard job-level (не шаговый): на dispatch с ветки job не стартует
        # вообще, поэтому ни секреты, ни App-токен не выдаются. Для
        # workflow_run/schedule левая часть `!=` истинна -- event-driven
        # путь и cron не ограничены.
        self.assertEqual(
            job.get("if"),
            "github.event_name != 'workflow_dispatch' "
            "|| github.ref == 'refs/heads/main'",
        )
        # Жёсткая граница помимо guard'а: environment с branch policy
        # «только main» (настраивается владельцем); без неё ветка могла бы
        # убрать guard и получить App-ключ.
        self.assertEqual(job.get("environment"), "merge-train")
        steps = [str(step.get("name") or "") for step in job["steps"]]
        self.assertIn("Admin App token", steps)
        self.assertIn("Run merge train", steps)
        self.assertLess(steps.index("Admin App token"), steps.index("Run merge train"))

    def test_app_token_is_write_only(self) -> None:
        # App-токен -- только POST dispatch'ей (script GET'ы не делает этим
        # клиентом). permission-* НЕ сужаем, как у merger'а: суженный
        # permission-actions токен получил 403 на всех repository_dispatch
        # meta-review в fah-verify (run 51265634396). Сужение -- только
        # repositories-список; чтения обслуживает GITHUB_TOKEN.
        steps = {
            str(step.get("name") or ""): step
            for step in self.doc["jobs"]["train"]["steps"]
        }
        with_ = steps["Admin App token"]["with"]
        self.assertEqual(
            set(with_),
            {"app-id", "private-key", "owner", "repositories"},
        )
        self.assertFalse(
            [key for key in with_ if str(key).startswith("permission-")]
        )
        repos = str(with_["repositories"]).split(",")
        self.assertIn("fah-verify", repos)
        self.assertIn("fah-proxy", repos)

    def test_run_step_gets_read_and_write_tokens_separately(self) -> None:
        # GH_TOKEN -- read-клиент (workflow token), APP_TOKEN -- write-клиент
        # (App). Один токен на всё невозможен: App не имеет checks/statuses,
        # а GITHUB_TOKEN не имеет actions: write.
        steps = {
            str(step.get("name") or ""): step
            for step in self.doc["jobs"]["train"]["steps"]
        }
        env = steps["Run merge train"]["env"]
        self.assertEqual(env["GH_TOKEN"], "${{ secrets.GITHUB_TOKEN }}")
        self.assertEqual(env["APP_TOKEN"], "${{ steps.app.outputs.token }}")

    def test_dispatch_actor_is_runtime_app_slug_bot(self) -> None:
        # Actor dispatch'а должен быть login'ом App'а из токена, а не
        # github.actor и не статичной строкой: иначе operator gate merger'а
        # получит не того actor'а.
        steps = {
            str(step.get("name") or ""): step
            for step in self.doc["jobs"]["train"]["steps"]
        }
        step = steps["Run merge train"]
        self.assertEqual(
            step["env"]["APP_SLUG"], "${{ steps.app.outputs.app-slug }}"
        )
        self.assertIn('dispatch_actor="${APP_SLUG}[bot]"', step["run"])
        self.assertNotIn("${{ github.actor }}", step["run"])

    def test_unconfirmed_label_is_passed_from_repository_variable(self) -> None:
        steps = {
            str(step.get("name") or ""): step
            for step in self.doc["jobs"]["train"]["steps"]
        }
        env = steps["Run merge train"]["env"]
        self.assertEqual(
            env[mdm.PR_UNCONFIRMED_LABEL_ENV],
            "${{ vars." + mdm.PR_UNCONFIRMED_LABEL_ENV + " }}",
        )

    def test_lane_concurrency_is_passed_from_repository_variable(self) -> None:        # Лимит полосы -- декларативная переменная репозитория, не константа
        # workflow: пусто -> default 1 в scripts/merge_train.py.
        steps = {
            str(step.get("name") or ""): step
            for step in self.doc["jobs"]["train"]["steps"]
        }
        env = steps["Run merge train"]["env"]
        self.assertEqual(
            env["HARNESS_MERGER_LANE_CONCURRENCY"],
            "${{ vars.HARNESS_MERGER_LANE_CONCURRENCY }}",
        )

    def test_retry_knobs_are_passed_from_repository_variables(self) -> None:
        # Self-retry skip-only цикла -- тоже декларативная настройка repository
        # variables: пусто -> default'ы scripts/merge_train.py (900/120 c).
        steps = {
            str(step.get("name") or ""): step
            for step in self.doc["jobs"]["train"]["steps"]
        }
        env = steps["Run merge train"]["env"]
        self.assertEqual(
            env["HARNESS_TRAIN_RETRY_BUDGET_SECONDS"],
            "${{ vars.HARNESS_TRAIN_RETRY_BUDGET_SECONDS }}",
        )
        self.assertEqual(
            env["HARNESS_TRAIN_RETRY_INTERVAL_SECONDS"],
            "${{ vars.HARNESS_TRAIN_RETRY_INTERVAL_SECONDS }}",
        )

    def test_auto_channels_flag_is_passed_from_repository_variable(self) -> None:
        # T133(2): ёмкость авто-каналов -- декларативная repository variable,
        # не константа: пусто/мусор -> off (прежнее поведение).
        steps = {
            str(step.get("name") or ""): step
            for step in self.doc["jobs"]["train"]["steps"]
        }
        env = steps["Run merge train"]["env"]
        self.assertEqual(
            env["HARNESS_AUTO_CHANNELS"], "${{ vars.HARNESS_AUTO_CHANNELS }}"
        )

    def test_retry_policy_knobs_are_passed_from_repository_variables(self) -> None:
        # PR-M1: все cap'ы/backoff -- декларативные repository variables;
        # пусто -> дефолты fah.config.yml/merge_train.py.
        steps = {
            str(step.get("name") or ""): step
            for step in self.doc["jobs"]["train"]["steps"]
        }
        env = steps["Run merge train"]["env"]
        for name in (
            mt.MERGER_ATTEMPTS_ENV,
            mt.PRE_REVIEW_RETRIES_ENV,
            mt.MERGE_FAILURE_RETRIES_ENV,
            mt.NATIVE_RERUNS_ENV,
            mt.NATIVE_RETRYABLE_CONCLUSIONS_ENV,
            mt.PRODUCER_ATTEMPTS_ENV,
            mt.PRODUCER_ATTEMPTS_COOLDOWN_ENV,
            mt.PRODUCER_PENDING_TTL_ENV,
            mt.PRODUCER_DISPATCH_LIMIT_ENV,
            mt.RETRY_BACKOFF_ENV,
            mt.TRAIN_WAIT_AFTER_DISPATCH_ENV,
        ):
            self.assertEqual(env[name], "${{ vars." + name + " }}", name)


class AutoChannelWorkflowTest(unittest.TestCase):
    """auto-channel.yml: отдельный workflow применяет proposals train'а.

    merge-train read-only, поэтому PR открывает именно этот workflow; он
    обязан: ходить только по завершении train'а на main, держать App-токен под
    общим ref-guard'ом, читать artifact workflow-токеном и запускать
    auto_channel.py, а не самому собирать YAML/guard руками.
    """

    PATH = ROOT / ".github" / "workflows" / "auto-channel.yml"
    GUARD = (
        "github.event_name != 'workflow_dispatch' "
        "|| github.ref == 'refs/heads/main'"
    )

    def setUp(self) -> None:
        self.doc = yaml.safe_load(self.PATH.read_text(encoding="utf-8")) or {}
        self.on = self.doc.get(True, self.doc.get("on")) or {}
        self.job = (self.doc.get("jobs") or {}).get("propose") or {}
        self.steps = {
            str(step.get("name") or ""): step
            for step in self.job.get("steps") or []
            if isinstance(step, dict)
        }

    def test_file_exists_and_triggers_on_merge_train_main(self) -> None:
        self.assertTrue(self.PATH.is_file())
        event = self.on.get("workflow_run") or {}
        self.assertEqual(event.get("workflows"), ["manage / merge-train"])
        self.assertEqual(event.get("types"), ["completed"])
        self.assertEqual(event.get("branches"), ["main"])

    def test_permissions_are_read_only_for_workflow_token(self) -> None:
        self.assertEqual(
            self.doc.get("permissions"),
            {
                "actions": "read",
                "contents": "read",
                "pull-requests": "read",
                "checks": "read",
            },
        )
        self.assertEqual(
            (self.doc.get("concurrency") or {}).get("group"),
            "manage-auto-channel",
        )
        self.assertFalse(
            (self.doc.get("concurrency") or {}).get("cancel-in-progress")
        )

    def test_app_token_step_is_under_common_ref_guard(self) -> None:
        self.assertEqual(str(self.job.get("if") or ""), self.GUARD)
        self.assertEqual(self.job.get("environment"), "merge-train")
        token = self.steps["Admin App token"]["with"]
        # permission-* не сужаем (как в merge-train.yml: суженный
        # permission-actions токен получал 403 на dispatch, run 51265634396);
        # heartbeat использует полный installation token этого App.
        self.assertFalse(
            [key for key in token if str(key).startswith("permission-")]
        )
        # Токен сужен до одного репозитория: target-репо только читаются.
        self.assertEqual(token["repositories"], "fah-manage-settings")
        self.assertEqual(
            set(token),
            {"app-id", "private-key", "owner", "repositories"},
        )

    def test_checkout_uses_app_token_and_plan_is_downloaded_read_only(self) -> None:
        checkout = next(
            step
            for step in self.job["steps"]
            if str(step.get("uses") or "").startswith("actions/checkout@")
        )
        self.assertEqual(checkout["with"]["ref"], "main")
        self.assertEqual(
            checkout["with"]["token"], "${{ steps.app.outputs.token }}"
        )
        download = self.steps["Download merge-train plan"]
        self.assertEqual(
            download["env"]["GH_TOKEN"], "${{ secrets.GITHUB_TOKEN }}"
        )
        self.assertEqual(
            download["env"]["RUN_ID"], "${{ github.event.workflow_run.id }}"
        )

    def test_apply_step_delegates_to_auto_channel_script(self) -> None:
        run = self.steps["Apply auto-channel proposals"]["run"]
        self.assertIn("scripts/auto_channel.py apply-all", run)
        self.assertIn("merge-train-plan.json", run)
        env = self.steps["Apply auto-channel proposals"]["env"]
        self.assertEqual(env["GH_TOKEN"], "${{ secrets.GITHUB_TOKEN }}")
        self.assertEqual(env["APP_TOKEN"], "${{ steps.app.outputs.token }}")
        # Данные artifact не интерполируются в run-скрипт.
        self.assertNotIn("${{ inputs.", run)


class MergerWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.doc = yaml.safe_load(MERGER_WORKFLOW.read_text(encoding="utf-8")) or {}

    def test_run_name_exposes_lane_channel_and_sha(self) -> None:
        # Lane в run-name -- источник карты занятости полос для merge-train
        # (runs API без artifact). Формат парсится merge_train.parse_run_lane.
        self.assertEqual(
            self.doc.get("run-name"),
            "manual-dev-merge ${{ inputs.lane }} ${{ inputs.channel_id }} "
            "${{ inputs.expected_head_sha }}",
        )

    def test_run_name_format_round_trips_through_parser(self) -> None:
        lane = "free-autonomy-harness/fah-shell"
        title = f"manual-dev-merge {lane} fah-shell-1 {HEAD_SHA}"
        self.assertEqual(mt.parse_run_lane({"display_title": title}), lane)
        self.assertTrue(
            mt.lane_occupancy(
                [{"id": 1, "status": "in_progress", "display_title": title}]
            ).is_busy(lane)
        )


if __name__ == "__main__":
    unittest.main()
