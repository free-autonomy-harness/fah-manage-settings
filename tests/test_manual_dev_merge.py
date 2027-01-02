"""Тесты frozen manual-channel merger.

Контракт: merge выполняется только для известного enabled channel и только
после exact repo/base/head/PR/SHA/path scope, известного pause state, native
success от независимого native App и НОВОГО meta-review от reviewer App на
exact SHA. Старый verdict, форк, stale SHA, foreign/missing App, path drift и
TOCTOU блокируют merge.
"""
from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, unquote, urlparse

import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import manual_dev_merge as mdm  # noqa: E402
from gh import GitHubError, parse_retry_after  # noqa: E402

HEAD_SHA = "a" * 40
NEW_HEAD_SHA = "b" * 40
REVIEWER_APP_ID = 424242
MANAGE_APP_ID = 130773
NATIVE_APP_ID = 15368
FOREIGN_APP_ID = 999
VERIFY_DETAILS = "https://github.com/free-autonomy-harness/fah-verify/actions/runs/777"
WORKFLOW = ROOT / ".github" / "workflows" / "manual-dev-merge.yml"
MANIFEST = ROOT / "manual-dev-channels.yml"

# Merge-behaviour tests must not depend on a manifest channel staying enabled:
# the manifest channels are short-lived audit records and are disabled once
# their PR is merged/closed. ManifestTest pins the manifest itself.
TEST_POLICY = mdm.ChannelPolicy(
    channel_id="test-channel",
    enabled=True,
    repository="free-autonomy-harness/fah-shell",
    base_ref="main",
    head_ref="manual/test-channel",
    pr=1,
    native_checks=("unit",),
    issue=None,
    issue_repo=None,
    allowed_paths=None,
)


def _enabled_fixture(policy: mdm.ChannelPolicy) -> mdm.ChannelPolicy:
    """Manifest entry as a behaviour-test fixture, independent of its
    enabled state in the frozen manifest (same principle as TEST_POLICY)."""
    return replace(policy, enabled=True)


def native_run(name: str = "unit", **overrides: object) -> dict:
    base = {
        "id": 10,
        "name": name,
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
        "id": 100,
        "name": "meta-review",
        "head_sha": HEAD_SHA,
        "status": "completed",
        "conclusion": "success",
        "app": {"id": REVIEWER_APP_ID},
        "details_url": VERIFY_DETAILS,
    }
    base.update(overrides)
    return base


def unavailable_run(**overrides: object) -> dict:
    base: dict = {
        "id": 200,
        "conclusion": "failure",
        "output": {
            "title": "meta-review: reviewer unavailable",
            "summary": "Verdict: `unavailable`\n\n- reviewer unavailable",
        },
    }
    base.update(overrides)
    return review_run(**base)


def reject_run(**overrides: object) -> dict:
    base: dict = {
        "id": 300,
        "conclusion": "failure",
        "output": {
            "title": "meta-review: reject",
            "summary": "Verdict: `reject`\n\n- changes are unsafe",
        },
    }
    base.update(overrides)
    return review_run(**base)


def stale_run(**overrides: object) -> dict:
    """Failure-вердикт «вердикт относится к прежнему head»: не content reject."""
    base: dict = {
        "id": 400,
        "conclusion": "failure",
        "output": {
            "title": "meta-review: head changed",
            "summary": (
                "head changed during review: verdict is not valid for the "
                "current head"
            ),
        },
    }
    base.update(overrides)
    return review_run(**base)


class FakeGH:
    """Local API double; ни одного live request."""

    def __init__(
        self,
        *,
        policy: mdm.ChannelPolicy | None = None,
        head_sha: str = HEAD_SHA,
        base_ref: str | None = None,
        head_ref: str | None = None,
        base_repo: str | None = None,
        head_repo: str | None = None,
        base_sha: str = "c" * 40,
        base_after_dispatch: str | None = None,
        pr_number: int | None = None,
        omit_pr_number: bool = False,
        omit_changed_files: bool = False,
        state: str = "open",
        draft: bool = False,
        merged: bool = False,
        mergeable_state: str = "clean",
        mergeable_state_after_dispatch: str | None = None,
        mergeable_state_sequence: list[str] | None = None,
        mergeable_sequence: list[bool | None] | None = None,
        pulls_errors: list[BaseException | None] | None = None,
        mergeable: bool | None = True,
        title: str = "manual channel PR",
        body: str = "Explicit frozen manual development change.",
        files: list[str] | None = None,
        file_entries: list[dict] | None = None,
        changed_files: int | None = None,
        native_runs: list[dict] | None = None,
        review_runs: list[dict] | None = None,
        pause_value: str | None = "false",
        pause_error: GitHubError | None = None,
        dispatch_creates_run: bool = True,
        dispatched_review: dict | None = None,
        dispatched_reviews: list[dict] | None = None,
        status_check_rollup: list[dict] | None = None,
        contents_blobs: dict[str, bytes] | None = None,
        contents_by_ref: dict[tuple[str, str], bytes] | None = None,
        git_refs: dict[str, str] | None = None,
        git_refs_after_dispatch: dict[str, str] | None = None,
        merge_base_sha: str | None = "e" * 40,
        head_after_dispatch: str | None = None,
        files_after_dispatch: list[str] | None = None,
        pause_after_dispatch: str | None = None,
        native_after_dispatch: list[dict] | None = None,
        review_after_dispatch: list[dict] | None = None,
        merge_response: dict | None = None,
        pr_list: list[dict] | None = None,
        pull_states: dict[int, dict] | None = None,
        core_dispatch_error: BaseException | None = None,
        issue_comments: list[dict] | None = None,
        commit_message: str = "",
        commit_date: str = "2026-01-01T00:00:00Z",
        labels: list[dict] | None = None,
        labels_after_dispatch: list[dict] | None = None,
    ) -> None:
        self.policy = policy or TEST_POLICY
        self.head_sha = head_sha
        self.base_ref = base_ref if base_ref is not None else self.policy.base_ref
        self.head_ref = head_ref if head_ref is not None else self.policy.head_ref
        self.base_repo = base_repo if base_repo is not None else self.policy.repository
        self.head_repo = head_repo if head_repo is not None else self.policy.repository
        self.base_sha = base_sha
        self.base_after_dispatch = base_after_dispatch
        self.pr_number = pr_number if pr_number is not None else self.policy.pr
        self.omit_pr_number = omit_pr_number
        self.omit_changed_files = omit_changed_files
        self.state = state
        self.draft = draft
        self.merged = merged
        self.mergeable_state = mergeable_state
        self.mergeable_state_after_dispatch = mergeable_state_after_dispatch
        self.mergeable_state_sequence = list(mergeable_state_sequence or [])
        self.mergeable_sequence = list(mergeable_sequence or [])
        self.pulls_errors = list(pulls_errors or [])
        self.pull_requests: list[str] = []
        self.mergeable = mergeable
        self.title = title
        self.body = body
        self.files = files if files is not None else ["src/main.py", "tests/test_main.py"]
        self.file_entries = file_entries
        self.changed_files = changed_files
        self.native_runs = native_runs if native_runs is not None else [native_run()]
        self.review_runs = list(review_runs or [])
        self.pause_value = pause_value
        self.pause_error = pause_error
        self.dispatch_creates_run = dispatch_creates_run
        self.dispatched_review = dispatched_review
        self.dispatched_reviews = list(dispatched_reviews or [])
        self.status_check_rollup = status_check_rollup
        self.contents_blobs = dict(contents_blobs or {})
        self.contents_by_ref = dict(contents_by_ref or {})
        self.git_refs = dict(git_refs or {})
        self.merge_base_sha = merge_base_sha
        self.compare_requests: list[str] = []
        self.git_refs_after_dispatch = (
            None
            if git_refs_after_dispatch is None
            else dict(git_refs_after_dispatch)
        )
        self.ref_requests: list[str] = []
        self.contents_requests: list[str] = []
        self.pull_list_requests: list[str] = []
        self.head_after_dispatch = head_after_dispatch
        self.files_after_dispatch = files_after_dispatch
        self.pause_after_dispatch = pause_after_dispatch
        self.native_after_dispatch = native_after_dispatch
        self.review_after_dispatch = review_after_dispatch
        self.merge_response = merge_response
        # None -- list endpoint отдаёт ровно текущий PR; список (в т.ч.
        # пустой) -- явный ответ для new self-канал тестов.
        self.pr_list = None if pr_list is None else [dict(item) for item in pr_list]
        # Per-PR overrides для GET /pulls/{n}: default -- payload текущего PR.
        # Нужны тестам policy-волны: live-состояние ЧУЖОГО канала (merged/
        # closed/open) отличается от состояния мерджащегося PR.
        self.pull_states = {
            int(number): dict(payload)
            for number, payload in (pull_states or {}).items()
        }
        self.merge_calls: list[tuple[str, dict]] = []
        self.dispatches: list[tuple[str, dict]] = []
        # T127 forward: repository_dispatch в fah-core (review-fix/merge-failure)
        # учитывается отдельно -- прежние проверки «ничего не диспатчилось в
        # verify/PR» сохраняют смысл, а форвард проверяется явно.
        self.core_dispatches: list[tuple[str, dict]] = []
        # Сбой отправки в fah-core (например 422): проверяет retryable-маркер.
        self.core_dispatch_error = core_dispatch_error
        # Review-fix launched-guard (гонка 26.12): ledger-комментарии PR и
        # head-коммит (маркеры/datetime) для TOCTOU- и forward-гейтов.
        self.issue_comments: list[dict] = list(issue_comments or [])
        self.commit_message: str = commit_message
        self.commit_date: str = commit_date
        # Unconfirmed-лейбл PR (план 1.2): список labels; после dispatch
        # можно подменить (TOCTOU-тест: лейбл появился между снимками).
        # Отдельные имена: self.labels занят журналом POST /labels.
        self.pr_labels = [dict(item) for item in (labels or [])]
        self.pr_labels_after_dispatch = (
            None
            if labels_after_dispatch is None
            else [dict(item) for item in labels_after_dispatch]
        )
        self.deletes: list[str] = []
        self.patches: list[tuple[str, dict]] = []
        self.labels: list[tuple[str, dict]] = []
        self.comments: list[tuple[str, dict]] = []

    def _current_files(self) -> list[str]:
        if self.files_after_dispatch is not None and self.dispatches:
            return self.files_after_dispatch
        return self.files

    def _current_base_sha(self) -> str:
        if self.base_after_dispatch is not None and self.dispatches:
            return self.base_after_dispatch
        return self.base_sha

    def _current_native(self) -> list[dict]:
        if self.native_after_dispatch is not None and self.dispatches:
            return self.native_after_dispatch
        return self.native_runs

    def _current_mergeable_state(self) -> str:
        if self.mergeable_state_sequence:
            return self.mergeable_state_sequence.pop(0)
        if self.mergeable_state_after_dispatch is not None and self.dispatches:
            return self.mergeable_state_after_dispatch
        return self.mergeable_state

    def _current_review(self) -> list[dict]:
        out = list(self.review_runs)
        if self.review_after_dispatch is not None and self.dispatches:
            out.extend(self.review_after_dispatch)
        return out

    def _current_git_refs(self) -> dict[str, str]:
        if self.git_refs_after_dispatch is not None and self.dispatches:
            return self.git_refs_after_dispatch
        return self.git_refs

    def _file_entries(self) -> list[dict]:
        if self.file_entries is not None:
            return [dict(item) for item in self.file_entries]
        return [
            {
                "filename": name,
                "status": "modified",
                "patch": f"@@\n+changed {name}\n",
            }
            for name in self._current_files()
        ]

    def get(self, path: str) -> object:
        if "/compare/" in path:
            self.compare_requests.append(path)
            if self.merge_base_sha is None:
                raise GitHubError(404, "Not Found", path)
            return {"merge_base_commit": {"sha": self.merge_base_sha}}
        if "/git/ref/" in path:
            self.ref_requests.append(path)
            parsed = urlparse(path)
            marker = "/git/ref/heads/"
            if marker not in parsed.path:
                raise AssertionError(f"unexpected git ref GET {path}")
            name = unquote(parsed.path.split(marker, 1)[1])
            sha = self._current_git_refs().get(name)
            if sha is None:
                raise GitHubError(404, "Not Found", path)
            return {
                "ref": f"refs/heads/{name}",
                "object": {"sha": sha, "type": "commit"},
            }
        if "/contents/" in path:
            self.contents_requests.append(path)
            parsed = urlparse(path)
            marker = "/contents/"
            literal = unquote(parsed.path.split(marker, 1)[1])
            ref = (parse_qs(parsed.query).get("ref") or [""])[0]
            if (literal, ref) in self.contents_by_ref:
                raw = self.contents_by_ref[(literal, ref)]
            elif literal in self.contents_blobs:
                raw = self.contents_blobs[literal]
            else:
                raise GitHubError(404, "Not Found", path)
            return {
                "type": "file",
                "encoding": "base64",
                "content": base64.b64encode(raw).decode("ascii"),
                "size": len(raw),
                "path": literal,
                "name": literal.rsplit("/", 1)[-1],
            }
        if "/files" in path:
            query = parse_qs(urlparse(path).query)
            page = int(query.get("page", ["1"])[0])
            return self._file_entries() if page == 1 else []
        if "check-runs" in path:
            query = parse_qs(urlparse(path).query)
            name = (query.get("check_name") or [""])[0]
            page = int(query.get("page", ["1"])[0])
            if page != 1:
                return {"check_runs": []}
            if name == "meta-review":
                return {"check_runs": [dict(run) for run in self._current_review()]}
            return {
                "check_runs": [
                    dict(run)
                    for run in self._current_native()
                    if str(run.get("name") or "") == name
                ]
            }
        if "/actions/variables/" in path:
            if self.pause_error is not None:
                raise self.pause_error
            if self.pause_value is None:
                raise GitHubError(404, "Not Found", path)
            return {"name": "HARNESS_PAUSED", "value": self.pause_value}
        if "/pulls" in path and "/pulls/" not in path:
            # List endpoint (new self-канал ищет PR по head SHA ветки).
            self.pull_list_requests.append(path)
            if self.pr_list is not None:
                return [dict(item) for item in self.pr_list]
            return [self._pr_payload()]
        if "/issues/" in path and path.endswith("/comments"):
            # Review-fix ledger-комментарии PR (merge_train TOCTOU-гейт).
            return list(self.issue_comments)
        if "/commits/" in path:
            # Head-коммит (merge_train forward-гейт: lifecycle-маркеры/дата).
            return {
                "commit": {"committer": {"date": self.commit_date},
                           "message": self.commit_message},
            }
        if "/pulls/" in path and path.split("?", 1)[0].endswith("/commits"):
            return [{"sha": self.head_sha}]
        if "/pulls/" in path:
            self.pull_requests.append(path)
            if self.pulls_errors:
                error = self.pulls_errors.pop(0)
                if error is not None:
                    raise error
            number = path.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
            try:
                override = self.pull_states.get(int(number))
            except ValueError:
                override = None
            if override is not None:
                payload = self._pr_payload()
                payload.update(override)
                return payload
            return self._pr_payload()
        raise AssertionError(f"unexpected GET {path}")

    def _pr_payload(self) -> dict:
        current_labels = (
            self.pr_labels_after_dispatch
            if self.pr_labels_after_dispatch is not None and self.dispatches
            else self.pr_labels
        )
        pr: dict[str, object] = {
            "labels": [dict(item) for item in current_labels],
            "state": self.state,
            "merged": self.merged,
            "merged_at": "2026-12-14T00:00:00Z" if self.merged else None,
            "draft": self.draft,
            "title": self.title,
            "body": self.body,
            "head": {
                "sha": self.head_sha,
                "ref": self.head_ref,
                "repo": {"full_name": self.head_repo},
            },
            "base": {
                "sha": self._current_base_sha(),
                "ref": self.base_ref,
                "repo": {"full_name": self.base_repo},
            },
            "mergeable": (
                self.mergeable_sequence.pop(0)
                if self.mergeable_sequence
                else self.mergeable
            ),
            "mergeable_state": self._current_mergeable_state(),
            "changed_files": (
                self.changed_files
                if self.changed_files is not None
                else len(self._current_files())
            ),
        }
        if self.status_check_rollup is not None:
            pr["statusCheckRollup"] = [dict(x) for x in self.status_check_rollup]
        if not self.omit_pr_number:
            pr["number"] = self.pr_number
        if not self.omit_changed_files:
            pr["changed_files"] = len(self._current_files()) if self.changed_files is None else self.changed_files
        else:
            pr.pop("changed_files", None)
        return pr

    def post(self, path: str, data: dict | None = None) -> object:
        payload = data or {}
        if path.endswith("/dispatches"):
            if path.startswith(f"/repos/{mdm.CORE_REPO}/dispatches"):
                if self.core_dispatch_error is not None:
                    raise self.core_dispatch_error
                self.core_dispatches.append((path, payload))
            else:
                self.dispatches.append((path, payload))
            if self.head_after_dispatch is not None:
                self.head_sha = self.head_after_dispatch
            if self.pause_after_dispatch is not None:
                self.pause_value = self.pause_after_dispatch
            if self.dispatch_creates_run:
                if self.dispatched_reviews:
                    run = self.dispatched_reviews.pop(0)
                else:
                    run = self.dispatched_review or review_run(
                        id=max([self._run_id(x) for x in self.review_runs] + [100]) + 1
                    )
                self.review_runs.append(dict(run))
            return None
        if "/comments" in path:
            self.comments.append((path, payload))
            return {"id": 1}
        if path.endswith("/labels"):
            self.labels.append((path, payload))
            return []
        raise AssertionError(f"unexpected POST {path}")

    def put(self, path: str, data: dict | None = None) -> object:
        if path.endswith("/merge"):
            self.merge_calls.append((path, dict(data or {})))
            return self.merge_response or {"merged": True, "sha": "d" * 40}
        raise AssertionError(f"unexpected PUT {path}")

    def patch(self, path: str, data: dict | None = None) -> object:
        self.patches.append((path, dict(data or {})))
        return {}

    def delete(self, path: str) -> object:
        self.deletes.append(path)
        return {}

    @staticmethod
    def _run_id(run: dict) -> int:
        try:
            return int(run.get("id") or 0)
        except (TypeError, ValueError):
            return 0


POLICIES = mdm.load_policy(MANIFEST)

# Self-канал policy-PR: канал для PR, меняющего policy-файл этого же репо.
SELF_POLICY = mdm.ChannelPolicy(
    channel_id="fah-manage-settings-999",
    enabled=True,
    repository="free-autonomy-harness/fah-manage-settings",
    base_ref="main",
    head_ref="feat/policy-wave",
    pr=999,
    native_checks=("test",),
    issue=None,
    issue_repo=None,
    allowed_paths=("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
)


def _channel_payload(policy: mdm.ChannelPolicy) -> dict:
    return {
        "enabled": policy.enabled,
        "repository": policy.repository,
        "base_ref": policy.base_ref,
        "head_ref": policy.head_ref,
        "pr": policy.pr,
        "native_checks": list(policy.native_checks),
        "issue": policy.issue,
        "issue_repo": policy.issue_repo,
        "allowed_paths": (
            None if policy.allowed_paths is None else list(policy.allowed_paths)
        ),
    }


def policy_document_bytes(*policies: mdm.ChannelPolicy) -> bytes:
    return yaml.safe_dump(
        {
            "version": 1,
            "owner": "free-autonomy-harness",
            "channels": {
                policy.channel_id: _channel_payload(policy) for policy in policies
            },
        },
        sort_keys=False,
    ).encode("utf-8")


def merge(
    gh: FakeGH,
    *,
    policy: mdm.ChannelPolicy | None = None,
    expected_head_sha: str = HEAD_SHA,
    pause_value: str | None = "false",
    review_wait_seconds: float = 0.0,
    result: dict | None = None,
) -> dict:
    policy = policy or gh.policy
    return mdm.merge_manual_dev_pr(
        gh,
        policy,
        expected_head_sha,
        reviewer_app_id=REVIEWER_APP_ID,
        manage_app_id=MANAGE_APP_ID,
        pause_value=pause_value,
        review_wait_seconds=review_wait_seconds,
        poll_interval=0.001,
        lane=policy.repository,
        result=result,
    )


class ManifestTest(unittest.TestCase):
    def test_enabled_channels_use_current_repository_names(self) -> None:
        stale = ("harness-core", "harness-work", "harness-console")
        problems: list[str] = []
        for channel_id, policy in POLICIES.items():
            if not policy.enabled:
                continue
            for field, value in (
                ("repository", policy.repository),
                ("issue_repo", policy.issue_repo),
            ):
                if value and any(old in value for old in stale):
                    problems.append(f"{channel_id}.{field}={value}")
        self.assertEqual(
            problems,
            [],
            "enabled channels must point at renamed repositories: " + "; ".join(problems),
        )

    def test_enabled_channels_are_exactly_the_current_open_wave(self) -> None:
        # Enabled-множество меняется только policy-PR'ами (merge PR сам канал
        # не выключает), поэтому в окне merge-волны оно детерминировано.
        # Инвариант после P10: каждый enabled-канал указывает на open PR
        # (live-аудит ветки), а merged/closed/superseded каналы выключены
        # audit-записями.
        # История: P2 добавляет 4 канала + self-62; P3 выключает self-62,
        # добавляет 6 каналов + self-64; P4 выключает 11 merged-enabled
        # (self-64, core-197/206/310, fah-shell-25, fah-work-21/37/38/39/40,
        # fah-docs-28) и добавляет 4 канала + self-66; P5 выключает 3
        # closed/merged (core-260/262, self-66) и добавляет fah-work-42
        # + self-68; P6 выключает 2 merged (fah-verify-17, self-68),
        # добавляет fah-verify-20 и self-69; P7 выключает merged self-69 и
        # добавляет fah-verify-23 + self-70.
        # P8 выключает merged fah-work-42 и self-70, superseded core-298
        # (split-стек fah-core-316/317/318), добавляет 9 каналов волны 8
        # (fah-core-312/313/316/317/318, fah-shell-30/29, fah-console-36/37)
        # + self-71 → ровно 35 enabled.
        # P9 выключает 13 merged-каналов (core-302, fah-connection-7,
        # fah-shell-26/27/28/29/30/31, fah-console-35/36/37,
        # fah-verify-23, self-71) и добавляет 5 каналов волны 9
        # (fah-core-319, fah-work-45, fah-docs-29, fah-verify-25,
        # fah-console-40) + self-72 → ровно 28 enabled.
        # P10 выключает merged core-272, fah-console-40 и self-72,
        # обновляет fah-verify-25 (head 944f3e11, paths −harness.keys.yml
        # +fah.config.yml) и fah-manage-settings-63 (head 7d38c6f5),
        # добавляет fah-manage-settings-67 и fah-work-49
        # + self-73 → ровно 28 enabled.
        # P11 выключает 8 merged-каналов (core-308, core-312, fah-core-316,
        # fah-core-319, fah-docs-29, fah-verify-25, fah-work-49, self-73),
        # обновляет fah-core-317 (rebase после merge #316: head 9dbb3bfa,
        # 19 файлов B вместо union-стека) и перепроверяет core-282
        # (head a05dc877 после rebase, paths без изменений), добавляет
        # 4 канала волны 11 (core-207, core-264, fah-docs-30,
        # fah-manage-settings-55) + self-74 → ровно 25 enabled.
        # P12 выключает merged self-74 и добавляет 4 канала волны 12
        # (fah-core-193, fah-work-50, fah-manage-settings-75,
        # fah-core-326) + self-76 → ровно 29 enabled.
        # P13 добавляет 4 канала волны 13 (fah-core-328, fah-verify-24,
        # fah-manage-settings-77, fah-verify-27) + self-79 → ровно 34 enabled.
        # P14 выключает 14 merged-каналов (core-209, core-chronicle-v2,
        # fah-work-41, fah-manage-settings-63/67/1, fah-verify-20,
        # fah-core-317, core-207, core-264, fah-manage-settings-55,
        # fah-core-326, fah-manage-settings-76, fah-manage-settings-79)
        # и добавляет 29 каналов волны 14, затем self-82 → ровно 50 enabled.
        # P15 выключает merged self-82 и добавляет 4 канала волны 15
        # (fah-core-329, fah-core-297, fah-shell-37, fah-verify-28)
        # + self-83 → ровно 54 enabled.
        # P16 выключает 11 merged/closed-каналов (fah-verify-19/27,
        # fah-core-318/193/271/309/297, fah-manage-settings-78/81/83,
        # fah-shell-33 closed) и добавляет 12 каналов волны 16 + self-89
        # → ровно 56 enabled.
        # P17 выключает 5 merged-каналов (fah-verify-21, fah-work-52,
        # fah-manage-settings-84/87/89) и добавляет 3 канала волны 17
        # (fah-core-335, fah-work-56, fah-shell-38); + self-91 из main
        # + self-90 → ровно 56 enabled.
        # P18: удалены 3 merged audit-канала (fah-manage-settings-80/91/90), добавлены 4 канала волны 18 (fah-core-325/321, fah-manage-settings-65, fah-shell-22) + self-93 → ровно 61 enabled.
        # P19: добавлены 2 канала волны 19 (fah-core-324, fah-docs-31) + self-95 → ровно 64 enabled.
        # P20: добавлены 4 канала волны 20 (fah-work-57/58, fah-core-338/339) + self-97 → ровно 69 enabled.
        # P21: удалены 4 merged-канала (fah-console-34/38/41/42), fah-verify-12
        # переписан под часть A сплита #12 (head 16d4bba, 5 файлов), добавлен
        # fah-verify-30 (часть B сплита) + self-98 → ровно 67 enabled.
        # P22 выключает 15 merged-каналов (fah-console-34/38/41/42 уже удалены
        # волной 21; fah-core-210/321/324/328/335, fah-manage-settings-92/93/94/
        # 95/96/97, fah-verify-22/24, fah-work-50/56), удаляет closed
        # fah-manage-settings-59, добавляет 3 канала волны 22
        # (fah-shell-40, fah-work-59, fah-verify-31) + self-99 → ровно 55 enabled.
        # P23 добавляет 3 канала волны 23 (fah-core-341, fah-console-43,
        # fah-shell-41) + self-100 → ровно 59 enabled.
        # P24 добавляет 6 каналов волны 24 (fah-core-346/347/348/349/350,
        # fah-core-332) + self-101 → ровно 66 enabled.
        # P25 добавляет 3 канала волны 25 (fah-core-351/352/353) + self-102
        # → ровно 70 enabled. PR#105 добавляет self-105 → ровно 71 enabled.
        # P27 добавляет 3 канала волны 27 (fah-connection-10, fah-core-355/356)
        # + self-106 → ровно 75 enabled.
        # P28 обновляет fah-verify-12 (head dd6fac0e, 6 путей:
        # +tests/test_workflow_dispatch_ref_guards.py) + self-108
        # → ровно 76 enabled.
        # P29 добавляет 2 канала волны 29 (fah-core-270/357) + self-109
        # → ровно 79 enabled.
        # P30 добавляет канал волны 30 (fah-core-359) + self-110 → ровно 81 enabled.
        # P31 добавляет 3 канала волны 31 (fah-core-362, fah-connection-11)
        # + self-112 → ровно 86 enabled (fah-core-358/360/361 отложены
        # в отдельную policy-волну после meta-review reject).
        # P32 (стек на P31) добавляет 8 каналов волны 32 (fah-core-365/366/
        # 358/360/361, fah-work-61, fah-manage-settings-113, fah-docs-32)
        # + self-115 → ровно 95 enabled. Суффикс-дубли fah-work-55b,
        # fah-verify-30b/31b и fah-manage-settings-111b убраны: без W-DUP
        # ослабления они дают E-DUP по repo+PR/head.
        # P33 возвращает 111b отдельной волной (111 остался открытым и без
        # канала) + self-116 → ровно 97 enabled.
        # P37 добавляет 6 каналов волны 37 (fah-core-371, fah-work-65/67,
        # fah-shell-44, fah-docs-33, fah-manage-settings-114) + self-124
        # → ровно 120 enabled.
        # P35 добавляет 3 суффикс-канала волны 35 (fah-verify-30b,
        # fah-work-55b, fah-core-352b) для дрейфа allowed_paths у открытых PR
        # и self-118 → ровно 135 enabled (131 на main + 4). Канал
        # fah-core-313b не включён: #313 merged, а main уже несёт
        # fah-core-313c с идентичными полями (точный дубль).
        # A-31 (2026-12-20, policy batch) добавляет 25 каналов из evidence
        # docs/plan/evidence/policy_channels_batch_2026-12-20.md + self-134
        # → ровно 161 enabled.
        # policy wave 2026-12-21b: добавляет fah-manage-settings-149,
        # suffix-каналы core-385b (6 файлов) и fah-console-46b (7 файлов)
        # + self-150 → ровно 210 enabled.
        # policy wave 2026-12-22a: добавляет fah-work-95, core-389/390/391
        # и fah-manage-settings-155 (native test=in_progress на момент
        # добавления; merger перепроверяет live) + self-156 → ровно 237 enabled.
        # policy wave 2026-12-22b: добавляет fah-verify-50,
        # fah-manage-settings-157/158, fah-work-99, core-386 (verified head
        # audit only; merger перепроверяет live) + self-159 → ровно 243 enabled.
        # policy wave 2026-12-23a: добавляет 9 живых открытых PR без канала
        # (core-412/401/399/398/397, fah-work-100, fah-docs-46/45,
        # fah-shell-54) + self этого policy-PR → было 266 enabled.
        # channel-cleanup PR #212 выключает 259 merged/closed каналов →
        # ровно 8 enabled (все live open: core-397/398, fah-core-320/366/366b/374,
        # fah-shell-54, fah-manage-settings-212).
        # policy wave 2026-12-23c: добавляет 4 канала для зелёных открытых PR
        # без канала (fah-docs-44/47/48, fah-manage-settings-201) + self-216
        # этого policy-PR → ровно 13 enabled.
        self.assertEqual(
            {cid for cid, p in POLICIES.items() if p.enabled},
            {
                # core-260/262 закрыты → P5 cleanup; fah-verify-17 merged → P6;
                # core-298 superseded split-стеком → P8 cleanup;
                # core-272, fah-console-40 merged → P10 cleanup;
                # core-308 merged → P11 cleanup
                # 3 still-open из policy#60 (остальные merged → P4/P9/P11/P14 cleanup)
                # fah-console-34 merged → P21 cleanup
                # P3: shell-26/27/28, console-35 и verify-23 merged → P9 cleanup; verify-19 → P16
                # still-open каналы P8 (core-312/316/317 merged → P11/P14; core-318 → P16)
                # 1 still-open канал P9 (319/29/25 merged → P11 cleanup)
                # 1 канал P11
                # 2 канала P12 (self-74, fah-core-326 merged → P12/P14; fah-core-193 → P16)
                # 3 канала P13 wave 13 (fah-verify-27 merged → P16)
                # self-79 выключен P14 (merged)
                # 25 каналов P14 wave 14 (78/81/33/271/309 merged → P16;
                # fah-verify-21/fah-work-52 merged → P17)
                # fah-console-38/41 merged → P21 cleanup
                # self-82 disabled in P15 (merged wave 14), kept for audit
                # self-83 disabled in P16 (merged wave 15), kept for audit
                # 3 канала P15 wave 15 (fah-core-297 merged → P16)
                # 12 каналов P16 wave 16 (84/87/89 merged → P17 cleanup)
                # fah-console-42 merged → P21 cleanup
                # self-83 merged → P16 cleanup
                # self-89: wave 16 self channel (disabled in P17), kept for audit
                # self-92: this policy PR's self channel
                # self-94: this policy PR's self channel
                # self-96: this policy PR's self channel
                # 3 канала P17 wave 17
                # self-93: this policy PR's self channel
                # self-95: this policy PR's self channel
                # self-97: this policy PR's self channel
                # P21 wave 21
                # self-98: this policy PR's self channel
                # P22 wave 22
                # self-99: this policy PR's self channel
                # P23 wave 23
                # self-100: this policy PR's self channel
                # P24 wave 24
                # self-101: this policy PR's self channel
                # P25 wave 25
                # self-102: this policy PR's self channel
                # self-105: dev-oauth rename fix self channel
                # P27 wave 27
                # self-106: this policy PR's self channel
                # self-108: this policy PR's self channel
                # P29 wave 29
                # self-109: this policy PR's self channel
                # P30 wave 30
                # self-110: this policy PR's self channel
                # fah-proxy#1: first fah-proxy channel on the merger circuit
                # self-104: this policy PR's self channel
                # P31 wave 31 (reduced: 358/360/361 deferred to a separate wave)
                # self-112: this policy PR's self channel
                # P32 wave 32 (stacked on wave 31)
                "fah-core-366",
                # self-115: this policy PR's self channel
                # wave 33: parallel merge-train lanes (#111)
                # self-116: this policy PR's self channel
                # wave 36: 11 channels + self-120 (fah-core-313 suffix deferred: E-DUP)
                "fah-core-320",
                # self-120: this policy PR's self channel
                # PR#107 channel: owner-only App token scope + cron merge-train
                # self-123: this policy PR's self channel
                # wave 37: live queue (6 channels)
                # self-124: this policy PR's self channel
                # fah-core-313c: suffix record for fah-core#313 (live 14-path set)
                # self-129: this policy PR's self channel
                "fah-core-366b",
                # P35 wave 35: suffix records for drifted allowed_paths
                # (fah-core-313b убран: #313 merged, main уже несёт
                # fah-core-313c с идентичными полями) + self-118.
                # A-31 policy batch (2026-12-20): 25 channels
                "fah-core-374",
                # T127 failed-PR channels + self-140
                "core-398",
                "core-397",
                "fah-shell-54",
                "fah-manage-settings-212",
                "fah-docs-44",
                "fah-docs-47",
                "fah-docs-48",
                "fah-manage-settings-201",
                "fah-manage-settings-216",
                "fah-manage-settings-218",
                "fah-manage-settings-217",
                "fah-manage-settings-119",
                "fah-verify-62",
                "fah-verify-63",
                "fah-verify-64",
                "fah-work-110",
                "fah-work-111",
                "fah-manage-settings-220",
                "fah-manage-settings-219",
                "fah-console-48",
                "fah-console-49",
                "fah-manage-settings-222",
                "fah-manage-settings-225",
                "fah-manage-settings-226",
                "fah-work-112",
                "fah-docs-49",
                "fah-docs-51",
                "fah-docs-52",
                "fah-manage-settings-230",
                "fah-work-113",
                "fah-work-114",
                "core-415",
                "fah-shell-56",
                "fah-verify-65",
                "fah-connection-21",
                "fah-connection-22",
                "fah-manage-settings-232",
                "fah-console-51",
                "fah-manage-settings-237",
                "core-417",
                "fah-manage-settings-258",
                "fah-manage-settings-239",
                "fah-manage-settings-265",
                "fah-console-53",
                "fah-manage-settings-267",
                "core-420",
                "fah-manage-settings-270",
                "fah-docs-54",
                "fah-manage-settings-271",
                "fah-manage-settings-233",
                "fah-manage-settings-231",
                "fah-manage-settings-236",
                "core-419",
                "fah-manage-settings-275",
                "fah-console-54",
                "fah-manage-settings-281",
                "fah-console-52",
                "fah-manage-settings-300",
                "fah-manage-settings-246",
                "fah-manage-settings-318",
                "fah-console-50",
                "fah-manage-settings-319",
                "fah-manage-settings-335",
                "fah-manage-settings-336",
                "core-421",
                "fah-manage-settings-320",
                "core-418",
                "fah-manage-settings-321",
                "core-416",
                "fah-manage-settings-322",
                "fah-manage-settings-277",
                "fah-manage-settings-337",
                "fah-manage-settings-338",
                "fah-manage-settings-339",
                "fah-docs-53",
                "fah-manage-settings-323",
                "fah-manage-settings-240",
                "fah-manage-settings-324",
                "fah-shell-58",
                "fah-manage-settings-325",
                "fah-shell-57",
                "fah-manage-settings-326",
                "fah-shell-59",
                "fah-manage-settings-341",
                "fah-verify-68",
                "fah-manage-settings-327",
                "fah-verify-67",
                "fah-manage-settings-328",
                "fah-work-120",
                "fah-manage-settings-329",
                "fah-work-119",
                "fah-manage-settings-330",
                "fah-work-117",
                "fah-manage-settings-332",
                "fah-work-116",
                "fah-manage-settings-333",
                "fah-work-118",
                "fah-manage-settings-331",
                "fah-work-115",
                "fah-manage-settings-334",
                "fah-work-123",
                "fah-manage-settings-342",
                "core-422",
                "fah-manage-settings-343",
                "fah-manage-settings-340",
                "fah-manage-settings-344",
                "fah-connection-23",
                "fah-manage-settings-346",
                "core-432",
                "fah-manage-settings-351",
                "fah-shell-61",
                "fah-manage-settings-366",
                "core-428",
                "fah-manage-settings-347",
                "core-424",
                "fah-manage-settings-357",
                "core-427",
                "fah-manage-settings-348",
                "fah-console-55",
                "fah-manage-settings-350",
                "core-425",
                "fah-manage-settings-349",
                "core-430",
                "fah-manage-settings-352",
                "core-426",
                "fah-manage-settings-353",
                "fah-work-136",
                "fah-manage-settings-372",
                "fah-shell-65",
                "fah-manage-settings-362",
                "fah-work-132",
                "fah-manage-settings-375",
                "core-431",
                "fah-manage-settings-355",
                "core-433",
                "fah-manage-settings-354",
                "core-429",
                "fah-manage-settings-356",
                "core-423",
                "fah-manage-settings-358",
                "fah-docs-55",
                "fah-manage-settings-359",
                "fah-work-130",
                "fah-manage-settings-377",
                "fah-shell-67",
                "fah-manage-settings-360",
                "fah-shell-62",
                "fah-manage-settings-365",
                "fah-shell-64",
                "fah-manage-settings-363",
                "fah-shell-63",
                "fah-manage-settings-364",
                "fah-shell-66",
                "fah-manage-settings-361",
                "fah-shell-60",
                "fah-manage-settings-367",
                "fah-verify-73",
                "fah-manage-settings-368",
                "fah-verify-72",
                "fah-manage-settings-369",
                "fah-verify-71",
                "fah-manage-settings-370",
                "fah-verify-70",
                "fah-manage-settings-371",
                "fah-work-128",
                "fah-manage-settings-379",
                "fah-work-126",
                "fah-manage-settings-381",
                "fah-work-135",
                "fah-manage-settings-373",
                "fah-work-124",
                "fah-manage-settings-383",
                "fah-work-131",
                "fah-manage-settings-376",
                "fah-work-129",
                "fah-manage-settings-378",
                "fah-work-127",
                "fah-manage-settings-380",
                "fah-work-125",
                "fah-manage-settings-382",
                "fah-manage-settings-384",
                "fah-manage-settings-385",
                "fah-manage-settings-345",
                "fah-manage-settings-386",
                "fah-manage-settings-388",
                "fah-manage-settings-389",
                "fah-console-56",
                "fah-manage-settings-387",
                "fah-console-57",
                "fah-manage-settings-390",
                "fah-work-137",
                "fah-manage-settings-392",
                "fah-console-58",
                "fah-manage-settings-393",
                "fah-verify-69",
                "fah-manage-settings-394",
                "fah-work-134",
                "fah-manage-settings-395",
                "fah-manage-settings-396",
                "fah-manage-settings-397",
                "fah-work-138",
                "fah-manage-settings-398",
                "fah-work-133",
                "fah-manage-settings-399",
                "fah-manage-settings-274",
                "fah-manage-settings-400",
                "fah-work-139",
                "fah-manage-settings-401",
                "fah-work-140",
                "fah-manage-settings-402",
                "core-437",
                "fah-manage-settings-405",
                "fah-work-144",
                "fah-manage-settings-415",
                "fah-manage-settings-403",
                "fah-manage-settings-406",
                "fah-shell-71",
                "fah-manage-settings-407",
                "fah-shell-70",
                "fah-manage-settings-408",
                "fah-verify-74",
                "fah-manage-settings-410",
                "fah-shell-69",
                "fah-manage-settings-409",
                "fah-shell-68",
                "fah-manage-settings-420",
                "fah-work-142",
                "fah-manage-settings-417",
                "fah-work-147",
                "fah-manage-settings-412",
                "fah-work-146",
                "fah-manage-settings-413",
                "fah-connection-24",
                "fah-manage-settings-424",
                "fah-work-141",
                "fah-manage-settings-418",
                "fah-work-145",
                "fah-manage-settings-414",
                "fah-work-143",
                "fah-manage-settings-416",
                "fah-console-59",
                "fah-manage-settings-428",
                "core-439",
                "fah-manage-settings-433",
                "fah-manage-settings-419",
                "fah-manage-settings-427",
                "core-438",
                "fah-manage-settings-445",
                "fah-connection-25",
                "fah-manage-settings-432",
                "fah-work-151",
                "fah-manage-settings-421",
                "fah-console-60",
                "fah-manage-settings-437",
                "fah-shell-72",
                "fah-manage-settings-429",
                "fah-verify-75",
                "fah-manage-settings-423",
                "fah-work-149",
                "fah-manage-settings-450",
                "fah-connection-27",
                "fah-manage-settings-451",
                "fah-docs-58",
                "fah-manage-settings-440",
                "fah-shell-73",
                "fah-manage-settings-441",
                "fah-work-152",
                "fah-manage-settings-425",
                "fah-docs-57",
                "fah-manage-settings-443",
                "fah-work-155",
                "fah-manage-settings-449",
                "fah-verify-76",
                "fah-manage-settings-430",
                "fah-connection-31",
                "fah-manage-settings-457",
                "core-440",
                "fah-manage-settings-470",
                "fah-work-159",
                "fah-manage-settings-456",
                "fah-work-157",
                "fah-manage-settings-460",
                "fah-shell-74",
                "fah-manage-settings-446",
                "fah-work-153",
                "fah-manage-settings-431",
                "core-443",
                "fah-manage-settings-473",
                "fah-verify-78",
                "fah-manage-settings-442",
                "fah-connection-30",
                "fah-manage-settings-466",
                "core-442",
                "fah-manage-settings-474",
                "fah-shell-80",
                "fah-manage-settings-479",
                "fah-console-61",
                "fah-manage-settings-467",
                "fah-work-158",
                "fah-manage-settings-459",
                "fah-verify-80",
                "fah-manage-settings-447",
                "core-444",
                "fah-manage-settings-481",
                "fah-shell-77",
                "fah-manage-settings-468",
                "fah-verify-79",
                "fah-manage-settings-448",
                "fah-work-156",
                "fah-manage-settings-464",
                "fah-docs-59",
                "fah-manage-settings-477",
                "fah-shell-78",
                "fah-manage-settings-471",
                "fah-work-154",
                "fah-manage-settings-469",
                "fah-shell-79",
                "fah-manage-settings-475",
                "fah-console-62",
                "fah-manage-settings-484",
                "fah-shell-81",
                "fah-manage-settings-478",
                "fah-connection-29",
                "fah-manage-settings-485",
                "fah-work-160",
                "fah-manage-settings-465",
                "fah-work-150",
                "fah-manage-settings-472",
                "fah-work-162",
                "fah-manage-settings-483",
                "fah-work-161",
                "fah-manage-settings-482",
                "fah-verify-82",
                "fah-manage-settings-486",
                "fah-connection-32",
                "fah-manage-settings-487",
                "fah-console-64",
                "fah-manage-settings-488",
                "fah-console-63",
                "fah-manage-settings-489",
                "core-447",
                "fah-manage-settings-494",
                "core-446",
                "fah-manage-settings-495",
                "core-451",
                "fah-manage-settings-490",
                "core-450",
                "fah-manage-settings-491",
                "core-449",
                "fah-manage-settings-492",
                "core-448",
                "fah-manage-settings-493",
                "core-453",
                "fah-manage-settings-510",
                "core-445",
                "fah-manage-settings-496",
                "fah-manage-settings-511",
                "fah-manage-settings-515",
                "core-452",
                "fah-manage-settings-502",
                "core-454",
                "fah-manage-settings-517",
                "fah-shell-83",
                "fah-manage-settings-497",
                "fah-shell-82",
                "fah-manage-settings-498",
                "fah-console-67",
                "fah-manage-settings-527",
                "fah-console-65",
                "fah-manage-settings-522",
                "fah-shell-84",
                "fah-manage-settings-513",
                "fah-work-168",
                "fah-manage-settings-500",
                "fah-shell-85",
                "fah-manage-settings-512",
                "core-455",
                "fah-manage-settings-523",
                "fah-work-166",
                "fah-manage-settings-501",
                "fah-work-163",
                "fah-manage-settings-508",
                "fah-verify-83",
                "fah-manage-settings-499",
                "fah-console-66",
                "fah-manage-settings-524",
                "fah-work-169",
                "fah-manage-settings-504",
                "fah-console-68",
                "fah-manage-settings-526",
                "fah-work-167",
                "fah-manage-settings-505",
                "fah-verify-84",
                "fah-manage-settings-503",
                "fah-work-165",
                "fah-manage-settings-506",
                "fah-verify-87",
                "fah-manage-settings-520",
                "fah-work-164",
                "fah-manage-settings-507",
                "fah-shell-88",
                "fah-manage-settings-518",
                "fah-shell-86",
                "fah-manage-settings-516",
                "core-456",
                "fah-manage-settings-528",
                "fah-work-173",
                "fah-manage-settings-548",
                "core-457",
                "fah-manage-settings-531",
                "fah-console-69",
                "fah-manage-settings-536",
                "core-441",
                "fah-manage-settings-559",
                "fah-verify-86",
                "fah-manage-settings-521",
                "fah-work-170",
                "fah-manage-settings-525",
                "fah-shell-87",
                "fah-manage-settings-519",
                "fah-shell-89",
                "fah-manage-settings-530",
                "core-459",
                "fah-manage-settings-537",
                "core-460",
                "fah-manage-settings-546",
                "fah-manage-settings-461",
                "fah-manage-settings-529",
                "fah-verify-81",
                "fah-manage-settings-533",
                "core-436",
                "fah-manage-settings-560",
                "fah-work-171",
                "fah-manage-settings-534",
                "fah-docs-62",
                "fah-manage-settings-539",
                "core-458",
                "fah-manage-settings-538",
                "fah-docs-60",
                "fah-manage-settings-541",
                "fah-connection-33",
                "fah-manage-settings-549",
                "core-461",
                "fah-manage-settings-552",
                "fah-docs-61",
                "fah-manage-settings-543",
                "core-463",
                "fah-manage-settings-557",
                "core-462",
                "fah-manage-settings-558",
                "core-464",
                "fah-manage-settings-572",
                "fah-manage-settings-535",
                "fah-manage-settings-544",
                "fah-shell-90",
                "fah-manage-settings-545",
                "fah-verify-88",
                "fah-manage-settings-547",
                "fah-console-71",
                "fah-manage-settings-550",
                "core-465",
                "fah-manage-settings-578",
                "fah-work-176",
                "fah-manage-settings-561",
                "core-467",
                "fah-manage-settings-579",
                "fah-work-172",
                "fah-manage-settings-555",
                "core-466",
                "fah-manage-settings-580",
                "fah-work-178",
                "fah-manage-settings-563",
                "fah-console-70",
                "fah-manage-settings-551",
                "fah-shell-92",
                "fah-manage-settings-553",
                "core-468",
                "fah-manage-settings-583",
                "fah-shell-91",
                "fah-manage-settings-554",
                "fah-docs-63",
                "fah-manage-settings-562",
                "fah-console-72",
                "fah-manage-settings-565",
                "core-469",
                "fah-manage-settings-585",
                "fah-work-148",
                "fah-manage-settings-556",
                "fah-manage-settings-567",
                "fah-manage-settings-568",
                "fah-work-180",
                "fah-manage-settings-564",
                "core-470",
                "fah-manage-settings-584",
                "fah-console-73",
                "fah-manage-settings-571",
                "fah-connection-35",
                "fah-manage-settings-588",
                "fah-work-181",
                "fah-manage-settings-566",
                "fah-verify-85",
                "fah-manage-settings-569",
                "fah-shell-93",
                "fah-manage-settings-573",
                "core-472",
                "fah-manage-settings-596",
                "core-473",
                "fah-manage-settings-599",
                "fah-work-183",
                "fah-manage-settings-574",
                "fah-connection-36",
                "fah-manage-settings-597",
                "fah-verify-90",
                "fah-manage-settings-570",
                "core-475",
                "fah-manage-settings-606",
                "fah-work-174",
                "fah-manage-settings-577",
                "fah-verify-91",
                "fah-manage-settings-581",
                "fah-shell-94",
                "fah-manage-settings-586",
                "fah-verify-89",
                "fah-manage-settings-582",
                "fah-shell-95",
                "fah-manage-settings-587",
                "fah-docs-64",
                "fah-manage-settings-589",
                "fah-console-75",
                "fah-manage-settings-604",
                "fah-work-184",
                "fah-manage-settings-590",
                "core-474",
                "fah-manage-settings-607",
                "fah-shell-96",
                "fah-manage-settings-592",
                "fah-connection-37",
                "fah-manage-settings-611",
                "core-476",
                "fah-manage-settings-612",
                "fah-docs-65",
                "fah-manage-settings-594",
                "fah-verify-94",
                "fah-manage-settings-613",
                "core-477",
                "fah-manage-settings-614",
                "fah-manage-settings-575",
                "fah-manage-settings-601",
                "fah-work-185",
                "fah-manage-settings-595",
                "core-478",
                "fah-manage-settings-617",
                "fah-verify-92",
                "fah-manage-settings-593",
                "fah-docs-66",
                "fah-manage-settings-609",
                "fah-connection-38",
                "fah-manage-settings-610",
                "core-479",
                "fah-manage-settings-618",
                "fah-work-186",
                "fah-manage-settings-608",
                "fah-shell-97",
                "fah-manage-settings-603",
                "fah-work-191",
                "fah-manage-settings-630",
                "fah-verify-65b",
                "fah-manage-settings-598",
                "core-481",
                "fah-manage-settings-621",
                "core-480",
                "fah-manage-settings-622",
                "fah-work-190",
                "fah-manage-settings-623",
                "fah-work-187",
                "fah-manage-settings-615",
                "fah-verify-93",
                "fah-manage-settings-602",
                "fah-work-188",
                "fah-manage-settings-624",
                "core-482",
                "fah-manage-settings-627",
                "fah-console-76",
                "fah-manage-settings-626",
                "fah-manage-settings-616",
                "fah-manage-settings-619",
                "fah-verify-95",
                "fah-manage-settings-620",
                "fah-work-177",
                "fah-manage-settings-625",
                "core-483",
                "fah-manage-settings-633",
                "core-484",
                "fah-manage-settings-634",
                "fah-connection-39",
                "fah-manage-settings-640",
                "fah-connection-26",
                "fah-manage-settings-642",
                "fah-connection-28",
                "fah-manage-settings-641",
                "core-486",
                "fah-manage-settings-648",
                "fah-shell-100",
                "fah-manage-settings-636",
                "core-485",
                "fah-manage-settings-649",
                "fah-shell-99",
                "fah-manage-settings-628",
                "core-487",
                "fah-manage-settings-657",
                "fah-work-189",
                "fah-manage-settings-631",
                "fah-docs-67",
                "fah-manage-settings-644",
                "fah-console-77",
                "fah-manage-settings-643",
                "fah-connection-40",
                "fah-manage-settings-656",
                "fah-work-193",
                "fah-manage-settings-651",
                "fah-shell-98",
                "fah-manage-settings-629",
                "fah-docs-56",
                "fah-manage-settings-645",
                "core-488",
                "fah-manage-settings-664",
                "fah-work-192",
                "fah-manage-settings-638",
                "fah-shell-75",
                "fah-manage-settings-647",
                "fah-work-194",
                "fah-manage-settings-655",
                "fah-console-74",
                "fah-manage-settings-659",
                "fah-docs-68",
                "fah-manage-settings-661",
                "fah-shell-76",
                "fah-manage-settings-650",
                "fah-shell-104",
                "fah-manage-settings-667",
                "fah-shell-101",
                "fah-manage-settings-646",
                "core-489",
                "fah-manage-settings-673",
                "fah-work-195",
                "fah-manage-settings-658",
                "fah-shell-102",
                "fah-manage-settings-653",
                "core-490",
                "fah-manage-settings-674",
                "fah-console-78",
                "fah-manage-settings-663",
                "core-494",
                "fah-manage-settings-688",
                "fah-verify-97",
                "fah-manage-settings-654",
                "fah-shell-103",
                "fah-manage-settings-662",
                "fah-manage-settings-652",
                "fah-manage-settings-665",
                "fah-manage-settings-632",
                "fah-manage-settings-666",
                "core-491",
                "fah-manage-settings-689",
                "fah-work-197",
                "fah-manage-settings-670",
                "fah-verify-98",
                "fah-manage-settings-669",
                "fah-console-82",
                "fah-manage-settings-696",
                "fah-work-179",
                "fah-manage-settings-681",
                "fah-connection-41",
                "fah-manage-settings-687",
                "fah-console-79",
                "fah-manage-settings-668",
                "fah-manage-settings-676",
                "fah-manage-settings-677",
                "fah-work-198",
                "fah-manage-settings-671",
                "core-497",
                "fah-manage-settings-691",
                "fah-manage-settings-679",
                "fah-manage-settings-680",
                "fah-verify-96",
                "fah-manage-settings-678",
                "fah-console-80",
                "fah-manage-settings-684",
                "core-496",
                "fah-manage-settings-692",
                "core-495",
                "fah-manage-settings-693",
                "fah-shell-105",
                "fah-manage-settings-686",
                "core-499",
                "fah-manage-settings-697",
                "core-498",
                "fah-manage-settings-698",
                "fah-connection-42",
                "fah-manage-settings-700",
                "core-500",
                "fah-manage-settings-701",
                "fah-docs-69",
                "fah-manage-settings-705",
                "fah-verify-100",
                "fah-manage-settings-690",
                "fah-shell-106",
                "fah-manage-settings-694",
                "fah-shell-109",
                "fah-manage-settings-702",
                "fah-verify-99",
                "fah-manage-settings-683",
                "fah-docs-70",
                "fah-manage-settings-706",
                "core-501",
                "fah-manage-settings-713",
                "fah-connection-43",
                "fah-manage-settings-712",
                "fah-work-199",
                "fah-manage-settings-675",
                "fah-shell-110",
                "fah-manage-settings-709",
                "core-502",
                "fah-manage-settings-723",
                "fah-verify-101",
                "fah-manage-settings-695",
                "core-503",
                "fah-manage-settings-728",
                "fah-connection-44",
                "fah-manage-settings-716",
                "fah-verify-103",
                "fah-manage-settings-703",
                "fah-work-204",
                "fah-manage-settings-704",
                "fah-console-83",
                "fah-manage-settings-717",
                "fah-shell-111",
                "fah-manage-settings-714",
                "fah-work-207",
                "fah-manage-settings-734",
                "fah-work-205",
                "fah-manage-settings-707",
                "fah-verify-102",
                "fah-manage-settings-715",
                "fah-docs-71",
                "fah-manage-settings-718",
                "fah-console-84",
                "fah-manage-settings-722",
                "fah-manage-settings-720",
                "fah-manage-settings-724",
                "fah-work-201",
                "fah-manage-settings-725",
                "fah-work-206",
                "fah-manage-settings-727",
                "fah-docs-72",
                "fah-manage-settings-729",
                "core-504",
                "fah-manage-settings-730",
                "core-506",
                "fah-manage-settings-739",
                "fah-work-209",
                "fah-manage-settings-732",
                "fah-connection-46",
                "fah-manage-settings-735",
                "fah-console-85",
                "fah-manage-settings-736",
                "core-505",
                "fah-manage-settings-740",
                "fah-shell-114",
                "fah-manage-settings-737",
                "fah-verify-105",
                "fah-manage-settings-738",
                "fah-shell-115",
                "fah-manage-settings-741",
                "fah-shell-112",
                "fah-manage-settings-747",
                "fah-docs-77",
                "fah-manage-settings-748",
                "fah-work-208",
                "fah-manage-settings-749",
                "core-507",
                "fah-manage-settings-751",
                "fah-shell-113",
                "fah-manage-settings-752",
                "fah-work-202",
                "fah-manage-settings-753",
                "fah-verify-113",
                "fah-manage-settings-754",
                "fah-manage-settings-750",
                "fah-manage-settings-756",
                "fah-manage-settings-731",
                "fah-manage-settings-757",
                "fah-connection-45",
                "fah-manage-settings-760",
                "core-508",
                "fah-manage-settings-763",
                "fah-console-86",
                "fah-manage-settings-761",
                "fah-docs-73",
                "fah-manage-settings-764",
                "core-509",
                "fah-manage-settings-762",
                "fah-work-211",
                "fah-manage-settings-765",
                "fah-work-210",
                "fah-manage-settings-758",
                "core-520",
                "fah-manage-settings-768",
                "fah-verify-115",
                "fah-manage-settings-772",
                "fah-work-219",
                "fah-manage-settings-769",
                "core-522",
                "fah-manage-settings-770",
                "fah-work-222",
                "fah-manage-settings-773",
                "fah-work-220",
                "fah-manage-settings-775",
                "core-525",
                "fah-manage-settings-778",
                "fah-work-221",
                "fah-manage-settings-779",
                "fah-manage-settings-777",
                "fah-manage-settings-780",
                "fah-work-223",
                "fah-manage-settings-781",
                "core-521",
                "fah-manage-settings-771",
                "fah-console-91",
                "fah-manage-settings-782",
                "fah-shell-123",
                "fah-manage-settings-783",
                "fah-connection-51",
                "fah-manage-settings-785",
                "core-528",
                "fah-manage-settings-786",
                "core-531",
                "fah-manage-settings-787",
                "fah-manage-settings-788",
                "fah-manage-settings-789",
                "fah-verify-116",
                "fah-manage-settings-776",
                "fah-work-224",
                "fah-manage-settings-784",
                "core-532",
                "fah-manage-settings-791",
                "fah-console-92",
                "fah-manage-settings-792",
                "fah-docs-78",
                "fah-manage-settings-793",
                "fah-connection-52",
                "fah-manage-settings-796",
                "fah-docs-79",
                "fah-manage-settings-794",
                "fah-docs-80",
                "fah-manage-settings-797",
                "fah-console-93",
                "fah-manage-settings-799",
                "fah-shell-125",
                "fah-manage-settings-801",
                "fah-shell-124",
                "fah-manage-settings-802",
                "core-537",
                "fah-manage-settings-804",
                "core-535",
                "fah-manage-settings-806",
                "core-546",
                "fah-manage-settings-808",
                "core-547",
                "fah-manage-settings-809",
                "core-548",
                "fah-manage-settings-810",
                "core-549",
                "fah-manage-settings-811",
                "fah-manage-settings-814",
                "fah-manage-settings-815",
                "fah-manage-settings-816",
                "fah-manage-settings-817",
            },
        )

    def test_required_channels_and_frozen_policy_are_exact(self) -> None:
        self.assertEqual(len(POLICIES), 1415)
        self.assertEqual(sum(1 for policy in POLICIES.values() if policy.enabled), 882)
        self.assertEqual(
            set(POLICIES),
            {
                "fah-shell-1",
                "fah-shell-2",
                "fah-docs-1",
                "harness-work-8",
                "harness-work-9",
                "core-233",
                "core-238",
                "core-239",
                "core-240",
                "fah-verify-native-4",
                "fah-verify-legacy-6",
                "fah-verify-1",
                "oauth-worker-tool-1",
                "oauth-worker-tool-2",
                "fah-manage-settings-2",
                "fah-manage-settings-operational-5",
                "core-241",
                "fah-manage-settings-6",
                "fah-manage-settings-61",
                "fah-manage-settings-62",
                "fah-manage-settings-64",
                "fah-shell-memory-3",
                "fah-docs-split2-c1",
                "fah-docs-split2-c2",
                "fah-docs-split2-c3",
                "fah-docs-split2-c4",
                "fah-docs-split2-c5",
                "fah-docs-split2-c6",
                "fah-docs-split2-c7",
                "fah-shell-labcheck-4",
                "harness-work-10",
                "fah-verify-8",
                "fah-manage-settings-7",
                "fah-manage-settings-8",
                "fah-manage-settings-9",
                "fah-manage-settings-10",
                "fah-manage-settings-13",
                "fah-manage-settings-14",
                "fah-shell-memory-part1",
                "fah-verify-budget",
                "fah-shell-memory-a",
                "harness-work-11",
                "fah-manage-settings-12",
                "fah-shell-memory-b",
                "fah-shell-memory-c",
                "fah-manage-settings-16",
                "core-248",
                "core-249",
                "core-250",
                "core-251",
                "core-252",
                "core-253",
                "core-254",
                "core-255",
                "core-256",
                "core-257",
                "core-258",
                "fah-docs-14",
                "fah-docs-15",
                "fah-verify-10",
                "fah-verify-11",
                "harness-work-13",
                "harness-work-14",
                "harness-work-15",
                "fah-manage-settings-18",
                "fah-manage-settings-19",
                "core-259",
                "core-260",
                "core-261",
                "core-262",
                "core-263",
                "harness-work-16",
                "harness-work-17",
                "fah-shell-13",
                "harness-console-18",
                "harness-console-19",
                "fah-manage-settings-15",
                "fah-manage-settings-17",
                "fah-manage-settings-20",
                "fah-manage-settings-21",
                "fah-manage-settings-23",
                "fah-manage-settings-24",
                "fah-manage-settings-22",
                "fah-docs-17",
                "oauth-worker-tool-4",
                "fah-shell-17",
                "fah-connection-6",
                "fah-work-23",
                "fah-verify-13",
                "fah-manage-settings-26",
                "fah-console-21",
                "core-docs-277",
                "fah-manage-settings-25",
                "fah-manage-settings-27",
                "fah-work-24-egress",
                "fah-docs-19",
                "fah-manage-settings-28",
                "core-daily-278",
                "core-c5-280",
                "core-c3-279",
                "fah-shell-15",
                "fah-manage-settings-29",
                "core-274",
                "core-276",
                "fah-manage-settings-30",
                "fah-console-22",
                "fah-shell-18",
                "fah-work-25-w1",
                "fah-work-26-testuser",
                "fah-manage-settings-31",
                "core-281",
                "core-282",
                "fah-verify-14",
                "fah-manage-settings-32",
                "fah-verify-15",
                "fah-manage-settings-35",
                "core-285",
                "fah-work-29",
                "fah-console-23",
                "oauth-worker-tool-5",
                "fah-manage-settings-36",
                "fah-manage-settings-37",
                "fah-docs-21",
                "fah-manage-settings-38",
                "oauth-worker-tool-6",
                "core-capabilities-284",
                "fah-work-30",
                "fah-manage-settings-39",
                "fah-docs-16",
                "fah-docs-18",
                "fah-manage-settings-40",
                "fah-docs-20",
                "fah-manage-settings-33",
                "fah-shell-ab-compare-c6",
                "core-283",
                "fah-manage-settings-34",
                "fah-console-25",
                "fah-console-24",
                "fah-console-27",
                "fah-work-31",
                "fah-work-28",
                "fah-work-19",
                "fah-manage-settings-41",
                "core-290",
                "oauth-worker-tool-7",
                "fah-manage-settings-43",
                "fah-manage-settings-45",
                "fah-manage-settings-46",
                "core-266",
                "core-298",
                "fah-console-32",
                "fah-console-33",
                "fah-manage-settings-56",
                "fah-connection-3",
                "fah-docs-22",
                "fah-shell-21",
                "fah-console-31",
                "fah-work-32",
                "fah-manage-settings-44",
                "fah-console-26",
                "fah-manage-settings-47",
                "fah-shell-parity-docstring",
                "fah-work-parity-sync",
                "fah-manage-settings-48",
                "fah-docs-23",
                "core-302",
                "core-307",
                "fah-verify-16",
                "fah-verify-18",
                "fah-manage-settings-54",
                "fah-docs-25",
                "fah-verify-17",
                "fah-manage-settings-53",
                "fah-manage-settings-49",
                "fah-connection-5",
                "core-273",
                "fah-manage-settings-50",
                "fah-work-33",
                "fah-manage-settings-51",
                "fah-shell-16",
                "fah-work-34",
                "fah-manage-settings-52",
                "core-268",
                "fah-manage-settings-42",
                "fah-docs-24",
                "fah-work-35",
                "fah-manage-settings-57",
                "fah-work-36",
                "fah-work-37",
                "fah-shell-23",
                "fah-shell-24",
                "fah-work-38",
                "fah-work-39",
                "fah-work-21",
                "fah-shell-25",
                "core-308",
                "core-310",
                "core-265",
                "core-209",
                "core-197",
                "core-chronicle-v2",
                "fah-connection-7",
                "fah-docs-27",
                "fah-work-40",
                "core-206",
                "fah-manage-settings-60",
                "fah-work-41",
                "fah-shell-27",
                "fah-shell-28",
                "fah-shell-26",
                "fah-verify-19",
                "fah-console-35",
                "fah-work-22",
                "fah-core-210",
                "fah-docs-28",
                "core-272",
                "fah-shell-31",
                "fah-manage-settings-63",
                "fah-manage-settings-1",
                "fah-manage-settings-66",
                "fah-work-42",
                "fah-manage-settings-68",
                "fah-verify-20",
                "fah-manage-settings-69",
                "fah-verify-23",
                "fah-manage-settings-70",
                # P8 wave 8
                "fah-core-312",
                "fah-core-313",
                "fah-core-316",
                "fah-core-317",
                "fah-core-318",
                "fah-shell-30",
                "fah-shell-29",
                "fah-console-36",
                "fah-console-37",
                "fah-manage-settings-71",
                # P9 wave 9
                "fah-core-319",
                "fah-work-45",
                "fah-docs-29",
                "fah-verify-25",
                "fah-console-40",
                "fah-manage-settings-72",
                # P10 wave 10
                "fah-manage-settings-67",
                "fah-work-49",
                "fah-manage-settings-73",
                # P11 wave 11
                "core-207",
                "core-264",
                "fah-docs-30",
                "fah-manage-settings-55",
                "fah-manage-settings-74",
                # P12 wave 12
                "fah-core-193",
                "fah-work-50",
                "fah-manage-settings-75",
                "fah-core-326",
                "fah-manage-settings-76",
                # P13 wave 13
                "fah-core-328",
                "fah-verify-24",
                "fah-manage-settings-77",
                "fah-verify-27",
                # self-79 disabled in P14 (merged), kept for audit
                "fah-manage-settings-79",
                # P14 wave 14
                "fah-verify-26",
                "fah-verify-21",
                "fah-verify-22",
                "fah-work-43",
                "fah-work-44",
                "fah-work-46",
                "fah-work-47",
                "fah-work-48",
                "fah-work-51",
                "fah-work-52",
                "fah-manage-settings-58",
                "fah-manage-settings-78",
                "fah-connection-8",
                "fah-connection-9",
                "fah-shell-32",
                "fah-shell-33",
                "fah-shell-34",
                "fah-shell-35",
                "fah-shell-36",
                "fah-manage-settings-81",
                "fah-work-53",
                "fah-work-54",
                "fah-verify-12",
                "fah-core-269",
                "fah-core-271",
                "fah-core-309",
                # P15 cleanup: self-82 disabled (merged wave 14), kept for audit
                "fah-manage-settings-82",
                # P15 wave 15
                "fah-core-329",
                "fah-core-297",
                "fah-shell-37",
                "fah-verify-28",
                # self-83: this policy PR's self channel
                "fah-manage-settings-83",
                # P16 wave 16
                "fah-core-331",
                "fah-work-55",
                "fah-verify-29",
                "fah-manage-settings-85",
                "fah-shell-39",
                "fah-core-334",
                "fah-manage-settings-84",
                "fah-manage-settings-86",
                "fah-manage-settings-87",
                "fah-manage-settings-88",
                "fah-core-336",
                "fah-manage-settings-92",
                # self-94: this policy PR's self channel
                "fah-manage-settings-94",
                # self-96: this policy PR's self channel
                "fah-manage-settings-96",
                # self-89: wave 16 self channel (disabled in P17), kept for audit
                "fah-manage-settings-89",
                # P17 wave 17
                "fah-core-335",
                "fah-work-56",
                "fah-shell-38",
                "fah-core-325",
                "fah-core-321",
                "fah-manage-settings-65",
                "fah-shell-22",
                # self-93: this policy PR's self channel
                "fah-manage-settings-93",
                "fah-core-324",
                "fah-docs-31",
                # self-95: this policy PR's self channel
                "fah-manage-settings-95",
                "fah-work-57",
                "fah-work-58",
                "fah-core-338",
                "fah-core-339",
                # self-97: this policy PR's self channel
                "fah-manage-settings-97",
                # P21 wave 21
                "fah-verify-30",
                # self-98: this policy PR's self channel
                "fah-manage-settings-98",
                # P22 wave 22
                # self-99: this policy PR's self channel
                "fah-shell-40",
                "fah-work-59",
                "fah-verify-31",
                "fah-manage-settings-99",
                # P23 wave 23
                "fah-core-341",
                "fah-console-43",
                "fah-shell-41",
                # self-100: this policy PR's self channel
                "fah-manage-settings-100",
                # P24 wave 24
                "fah-core-346",
                "fah-core-347",
                "fah-core-348",
                "fah-core-349",
                "fah-core-350",
                "fah-core-332",
                # self-101: this policy PR's self channel
                "fah-manage-settings-101",
                # P25 wave 25
                "fah-core-351",
                "fah-core-352",
                "fah-core-353",
                # self-102: this policy PR's self channel
                "fah-manage-settings-102",
                # self-105: dev-oauth rename fix self channel
                "fah-manage-settings-105",
                # P27 wave 27
                "fah-connection-10",
                "fah-core-355",
                "fah-core-356",
                # self-106: this policy PR's self channel
                "fah-manage-settings-106",
                # self-108: this policy PR's self channel
                "fah-manage-settings-108",
                # P29 wave 29
                "fah-core-270",
                "fah-core-357",
                # self-109: this policy PR's self channel
                "fah-manage-settings-109",
                # P30 wave 30
                "fah-core-359",
                # self-110: this policy PR's self channel
                "fah-manage-settings-110",
                # fah-proxy#1: merger circuit for the new fah-proxy repo
                "fah-proxy-1",
                # self-104: this policy PR's self channel
                "fah-manage-settings-104",
                # P31 wave 31 (reduced: 358/360/361 deferred to a separate wave)
                "fah-core-362",
                "fah-connection-11",
                # self-112: this policy PR's self channel
                "fah-manage-settings-112",
                # P32 wave 32 (stacked on wave 31)
                "fah-core-365",
                "fah-core-366",
                "fah-work-61",
                "fah-manage-settings-113",
                "fah-core-358",
                "fah-core-360",
                "fah-core-361",
                "fah-docs-32",
                # self-115: this policy PR's self channel
                "fah-manage-settings-115",
                # wave 33: parallel merge-train lanes (#111)
                "fah-manage-settings-111b",
                # self-116: this policy PR's self channel
                "fah-manage-settings-116",
                # wave 36: 11 channels + self-120 (fah-core-313 suffix deferred: E-DUP)
                "fah-core-320",
                "fah-core-369",
                "fah-core-370",
                "fah-work-62",
                "fah-work-63",
                "fah-work-66",
                "fah-shell-42",
                "fah-shell-43",
                "fah-verify-32",
                "fah-verify-34",
                "fah-connection-12",
                # self-120: this policy PR's self channel
                "fah-manage-settings-120",
                "fah-manage-settings-121",
                "fah-manage-settings-122",
                # PR#107 channel: owner-only App token scope + cron merge-train
                "fah-manage-settings-107",
                # self-123: this policy PR's self channel
                "fah-manage-settings-123",
                # wave 37: live queue (6 channels)
                "fah-core-371",
                "fah-work-65",
                "fah-work-67",
                "fah-shell-44",
                "fah-docs-33",
                "fah-manage-settings-114",
                # self-124: this policy PR's self channel
                "fah-manage-settings-124",
                "fah-manage-settings-125",
                "fah-manage-settings-126",
                "fah-manage-settings-127",
                "fah-manage-settings-128",
                # fah-core-313c: suffix record for fah-core#313 (live 14-path set)
                "fah-core-313c",
                # self-129: this policy PR's self channel
                "fah-manage-settings-129",
                "fah-core-341b",
                "fah-core-366b",
                "fah-core-375",
                "fah-manage-settings-135",
                "fah-manage-settings-136",
                # P35 wave 35: suffix records for drifted allowed_paths
                # (fah-core-313b убран: #313 merged, main уже несёт
                # fah-core-313c с идентичными полями) + self-118.
                "fah-verify-30b",
                "fah-work-55b",
                "fah-core-352b",
                "fah-manage-settings-118",
                # A-31 policy batch (2026-12-20)
                "fah-core-374",
                "fah-core-373",
                "fah-core-368",
                "fah-core-364",
                "fah-work-73",
                "fah-work-72",
                "fah-work-71",
                "fah-work-70",
                "fah-work-69",
                "fah-work-68",
                "fah-work-64",
                "fah-verify-36",
                "fah-verify-35",
                "fah-verify-33",
                "fah-shell-47",
                "fah-shell-46",
                "fah-shell-45",
                "fah-connection-16",
                "fah-connection-15",
                "fah-connection-14",
                "fah-connection-13",
                "fah-docs-36",
                "fah-docs-35",
                "fah-docs-34",
                "fah-console-46",
                "fah-manage-settings-134",
                # T127 failed-PR channels + self-140
                "fah-manage-settings-138",
                "fah-work-80",
                "fah-core-381",
                "fah-manage-settings-140",
                "fah-work-81",
                "fah-work-82",
                "fah-work-83",
                "fah-work-84",
                "fah-core-380",
                "fah-core-377",
                "fah-core-378",
                "fah-verify-42",
                "fah-verify-43",
                "fah-manage-settings-139",
                "fah-manage-settings-132",
                "fah-docs-38",
                "fah-manage-settings-141",
                "fah-work-77",
                "fah-work-85",
                "fah-work-79",
                "fah-work-76",
                "fah-work-75",
                "fah-work-74",
                "core-382",
                "core-379",
                "fah-manage-settings-143",
                "fah-manage-settings-137",
                "fah-verify-38",
                "fah-verify-40",
                "fah-verify-37",
                "fah-manage-settings-144",
                "core-383",
                "core-384",
                "fah-manage-settings-142",
                "fah-verify-46",
                "fah-manage-settings-145",
                "core-385",
                "fah-work-86",
                "fah-manage-settings-146",
                "fah-manage-settings-147",
                "fah-work-87",
                "core-387",
                "fah-verify-45",
                "fah-verify-44",
                "fah-manage-settings-148",
                "fah-manage-settings-149",
                "core-385b",
                "fah-console-46b",
                "fah-manage-settings-150",
                "fah-shell-48",
                "fah-shell-49",
                "fah-shell-50",
                "fah-shell-51",
                "fah-shell-52",
                "fah-connection-18",
                "fah-connection-19",
                "fah-connection-20",
                "fah-docs-37",
                "fah-work-88",
                "fah-work-90",
                "fah-work-91",
                "fah-work-92",
                "fah-work-93",
                "fah-work-94",
                "fah-manage-settings-151",
                "fah-work-96",
                "fah-manage-settings-152",
                "fah-work-89",
                "fah-connection-17",
                "fah-manage-settings-153",
                "fah-work-95",
                "core-389",
                "core-390",
                "core-391",
                "fah-manage-settings-155",
                "fah-manage-settings-156",
                "fah-verify-50",
                "fah-manage-settings-157",
                "fah-manage-settings-158",
                "fah-work-99",
                "core-386",
                "fah-manage-settings-159",
                "fah-manage-settings-164",
                "fah-manage-settings-165",
                "core-388",
                "fah-manage-settings-180",
                "fah-docs-43",
                "fah-docs-42",
                "fah-docs-41",
                "fah-docs-40",
                "fah-docs-39",
                "fah-shell-55",
                "fah-shell-53",
                "fah-manage-settings-160",
                "fah-manage-settings-190",
                "core-412",
                "core-401",
                "core-399",
                "core-398",
                "core-397",
                "fah-work-100",
                "fah-docs-46",
                "fah-docs-45",
                "fah-shell-54",
                "fah-manage-settings-204",
                "fah-manage-settings-212",
                "fah-docs-44",
                "fah-docs-47",
                "fah-docs-48",
                "fah-manage-settings-201",
                "fah-manage-settings-216",
                "fah-manage-settings-218",
                "fah-manage-settings-217",
                "fah-manage-settings-119",
                "fah-verify-62",
                "fah-verify-63",
                "fah-verify-64",
                "fah-work-110",
                "fah-work-111",
                "fah-manage-settings-220",
                "fah-manage-settings-219",
                "fah-console-48",
                "fah-console-49",
                "fah-manage-settings-222",
                "fah-manage-settings-225",
                "fah-manage-settings-226",
                "fah-work-112",
                "fah-docs-49",
                "fah-docs-51",
                "fah-docs-52",
                "fah-manage-settings-230",
                "fah-work-113",
                "fah-work-114",
                "core-415",
                "fah-shell-56",
                "fah-verify-65",
                "fah-connection-21",
                "fah-connection-22",
                "fah-manage-settings-232",
                "fah-console-51",
                "fah-manage-settings-237",
                "core-417",
                "fah-manage-settings-258",
                "fah-manage-settings-239",
                "fah-manage-settings-265",
                "fah-console-53",
                "fah-manage-settings-267",
                "core-420",
                "fah-manage-settings-270",
                "fah-docs-54",
                "fah-manage-settings-271",
                "fah-manage-settings-233",
                "fah-manage-settings-231",
                "fah-manage-settings-236",
                "core-419",
                "fah-manage-settings-275",
                "fah-console-54",
                "fah-manage-settings-281",
                "fah-console-52",
                "fah-manage-settings-300",
                "fah-manage-settings-246",
                "fah-manage-settings-318",
                "fah-console-50",
                "fah-manage-settings-319",
                "fah-manage-settings-335",
                "fah-manage-settings-336",
                "core-421",
                "fah-manage-settings-320",
                "core-418",
                "fah-manage-settings-321",
                "core-416",
                "fah-manage-settings-322",
                "fah-manage-settings-277",
                "fah-manage-settings-337",
                "fah-manage-settings-338",
                "fah-manage-settings-339",
                "fah-docs-53",
                "fah-manage-settings-323",
                "fah-manage-settings-240",
                "fah-manage-settings-324",
                "fah-shell-58",
                "fah-manage-settings-325",
                "fah-shell-57",
                "fah-manage-settings-326",
                "fah-shell-59",
                "fah-manage-settings-341",
                "fah-verify-68",
                "fah-manage-settings-327",
                "fah-verify-67",
                "fah-manage-settings-328",
                "fah-work-120",
                "fah-manage-settings-329",
                "fah-work-119",
                "fah-manage-settings-330",
                "fah-work-117",
                "fah-manage-settings-332",
                "fah-work-116",
                "fah-manage-settings-333",
                "fah-work-118",
                "fah-manage-settings-331",
                "fah-work-115",
                "fah-manage-settings-334",
                "fah-work-123",
                "fah-manage-settings-342",
                "core-422",
                "fah-manage-settings-343",
                "fah-manage-settings-340",
                "fah-manage-settings-344",
                "fah-connection-23",
                "fah-manage-settings-346",
                "core-432",
                "fah-manage-settings-351",
                "fah-shell-61",
                "fah-manage-settings-366",
                "core-428",
                "fah-manage-settings-347",
                "core-424",
                "fah-manage-settings-357",
                "core-427",
                "fah-manage-settings-348",
                "fah-console-55",
                "fah-manage-settings-350",
                "core-425",
                "fah-manage-settings-349",
                "core-430",
                "fah-manage-settings-352",
                "core-426",
                "fah-manage-settings-353",
                "fah-work-136",
                "fah-manage-settings-372",
                "fah-shell-65",
                "fah-manage-settings-362",
                "fah-work-132",
                "fah-manage-settings-375",
                "core-431",
                "fah-manage-settings-355",
                "core-433",
                "fah-manage-settings-354",
                "core-429",
                "fah-manage-settings-356",
                "core-423",
                "fah-manage-settings-358",
                "fah-docs-55",
                "fah-manage-settings-359",
                "fah-work-130",
                "fah-manage-settings-377",
                "fah-shell-67",
                "fah-manage-settings-360",
                "fah-shell-62",
                "fah-manage-settings-365",
                "fah-shell-64",
                "fah-manage-settings-363",
                "fah-shell-63",
                "fah-manage-settings-364",
                "fah-shell-66",
                "fah-manage-settings-361",
                "fah-shell-60",
                "fah-manage-settings-367",
                "fah-verify-73",
                "fah-manage-settings-368",
                "fah-verify-72",
                "fah-manage-settings-369",
                "fah-verify-71",
                "fah-manage-settings-370",
                "fah-verify-70",
                "fah-manage-settings-371",
                "fah-work-128",
                "fah-manage-settings-379",
                "fah-work-126",
                "fah-manage-settings-381",
                "fah-work-135",
                "fah-manage-settings-373",
                "fah-work-124",
                "fah-manage-settings-383",
                "fah-work-131",
                "fah-manage-settings-376",
                "fah-work-129",
                "fah-manage-settings-378",
                "fah-work-127",
                "fah-manage-settings-380",
                "fah-work-125",
                "fah-manage-settings-382",
                "fah-manage-settings-384",
                "fah-manage-settings-385",
                "fah-manage-settings-345",
                "fah-manage-settings-386",
                "fah-manage-settings-388",
                "fah-manage-settings-389",
                "fah-console-56",
                "fah-manage-settings-387",
                "fah-console-57",
                "fah-manage-settings-390",
                "fah-work-137",
                "fah-manage-settings-392",
                "fah-console-58",
                "fah-manage-settings-393",
                "fah-verify-69",
                "fah-manage-settings-394",
                "fah-work-134",
                "fah-manage-settings-395",
                "fah-manage-settings-396",
                "fah-manage-settings-397",
                "fah-work-138",
                "fah-manage-settings-398",
                "fah-work-133",
                "fah-manage-settings-399",
                "fah-manage-settings-274",
                "fah-manage-settings-400",
                "fah-work-139",
                "fah-manage-settings-401",
                "fah-work-140",
                "fah-manage-settings-402",
                "core-437",
                "fah-manage-settings-405",
                "fah-work-144",
                "fah-manage-settings-415",
                "fah-manage-settings-403",
                "fah-manage-settings-406",
                "fah-shell-71",
                "fah-manage-settings-407",
                "fah-shell-70",
                "fah-manage-settings-408",
                "fah-verify-74",
                "fah-manage-settings-410",
                "fah-shell-69",
                "fah-manage-settings-409",
                "fah-shell-68",
                "fah-manage-settings-420",
                "fah-work-142",
                "fah-manage-settings-417",
                "fah-work-147",
                "fah-manage-settings-412",
                "fah-work-146",
                "fah-manage-settings-413",
                "fah-connection-24",
                "fah-manage-settings-424",
                "fah-work-141",
                "fah-manage-settings-418",
                "fah-work-145",
                "fah-manage-settings-414",
                "fah-work-143",
                "fah-manage-settings-416",
                "fah-console-59",
                "fah-manage-settings-428",
                "core-439",
                "fah-manage-settings-433",
                "fah-manage-settings-419",
                "fah-manage-settings-427",
                "core-438",
                "fah-manage-settings-445",
                "fah-connection-25",
                "fah-manage-settings-432",
                "fah-work-151",
                "fah-manage-settings-421",
                "fah-console-60",
                "fah-manage-settings-437",
                "fah-shell-72",
                "fah-manage-settings-429",
                "fah-verify-75",
                "fah-manage-settings-423",
                "fah-work-149",
                "fah-manage-settings-450",
                "fah-connection-27",
                "fah-manage-settings-451",
                "fah-docs-58",
                "fah-manage-settings-440",
                "fah-shell-73",
                "fah-manage-settings-441",
                "fah-work-152",
                "fah-manage-settings-425",
                "fah-docs-57",
                "fah-manage-settings-443",
                "fah-work-155",
                "fah-manage-settings-449",
                "fah-verify-76",
                "fah-manage-settings-430",
                "fah-connection-31",
                "fah-manage-settings-457",
                "core-440",
                "fah-manage-settings-470",
                "fah-work-159",
                "fah-manage-settings-456",
                "fah-work-157",
                "fah-manage-settings-460",
                "fah-shell-74",
                "fah-manage-settings-446",
                "fah-work-153",
                "fah-manage-settings-431",
                "core-443",
                "fah-manage-settings-473",
                "fah-verify-78",
                "fah-manage-settings-442",
                "fah-connection-30",
                "fah-manage-settings-466",
                "core-442",
                "fah-manage-settings-474",
                "fah-shell-80",
                "fah-manage-settings-479",
                "fah-console-61",
                "fah-manage-settings-467",
                "fah-work-158",
                "fah-manage-settings-459",
                "fah-verify-80",
                "fah-manage-settings-447",
                "core-444",
                "fah-manage-settings-481",
                "fah-shell-77",
                "fah-manage-settings-468",
                "fah-verify-79",
                "fah-manage-settings-448",
                "fah-work-156",
                "fah-manage-settings-464",
                "fah-docs-59",
                "fah-manage-settings-477",
                "fah-shell-78",
                "fah-manage-settings-471",
                "fah-work-154",
                "fah-manage-settings-469",
                "fah-shell-79",
                "fah-manage-settings-475",
                "fah-console-62",
                "fah-manage-settings-484",
                "fah-shell-81",
                "fah-manage-settings-478",
                "fah-connection-29",
                "fah-manage-settings-485",
                "fah-work-160",
                "fah-manage-settings-465",
                "fah-work-150",
                "fah-manage-settings-472",
                "fah-work-162",
                "fah-manage-settings-483",
                "fah-work-161",
                "fah-manage-settings-482",
                "fah-verify-82",
                "fah-manage-settings-486",
                "fah-connection-32",
                "fah-manage-settings-487",
                "fah-console-64",
                "fah-manage-settings-488",
                "fah-console-63",
                "fah-manage-settings-489",
                "core-447",
                "fah-manage-settings-494",
                "core-446",
                "fah-manage-settings-495",
                "core-451",
                "fah-manage-settings-490",
                "core-450",
                "fah-manage-settings-491",
                "core-449",
                "fah-manage-settings-492",
                "core-448",
                "fah-manage-settings-493",
                "core-453",
                "fah-manage-settings-510",
                "core-445",
                "fah-manage-settings-496",
                "fah-manage-settings-511",
                "fah-manage-settings-515",
                "core-452",
                "fah-manage-settings-502",
                "core-454",
                "fah-manage-settings-517",
                "fah-shell-83",
                "fah-manage-settings-497",
                "fah-shell-82",
                "fah-manage-settings-498",
                "fah-console-67",
                "fah-manage-settings-527",
                "fah-console-65",
                "fah-manage-settings-522",
                "fah-shell-84",
                "fah-manage-settings-513",
                "fah-work-168",
                "fah-manage-settings-500",
                "fah-shell-85",
                "fah-manage-settings-512",
                "core-455",
                "fah-manage-settings-523",
                "fah-work-166",
                "fah-manage-settings-501",
                "fah-work-163",
                "fah-manage-settings-508",
                "fah-verify-83",
                "fah-manage-settings-499",
                "fah-console-66",
                "fah-manage-settings-524",
                "fah-work-169",
                "fah-manage-settings-504",
                "fah-console-68",
                "fah-manage-settings-526",
                "fah-work-167",
                "fah-manage-settings-505",
                "fah-verify-84",
                "fah-manage-settings-503",
                "fah-work-165",
                "fah-manage-settings-506",
                "fah-verify-87",
                "fah-manage-settings-520",
                "fah-work-164",
                "fah-manage-settings-507",
                "fah-shell-88",
                "fah-manage-settings-518",
                "fah-shell-86",
                "fah-manage-settings-516",
                "core-456",
                "fah-manage-settings-528",
                "fah-work-173",
                "fah-manage-settings-548",
                "core-457",
                "fah-manage-settings-531",
                "fah-console-69",
                "fah-manage-settings-536",
                "core-441",
                "fah-manage-settings-559",
                "fah-verify-86",
                "fah-manage-settings-521",
                "fah-work-170",
                "fah-manage-settings-525",
                "fah-shell-87",
                "fah-manage-settings-519",
                "fah-shell-89",
                "fah-manage-settings-530",
                "core-459",
                "fah-manage-settings-537",
                "core-460",
                "fah-manage-settings-546",
                "fah-manage-settings-461",
                "fah-manage-settings-529",
                "fah-verify-81",
                "fah-manage-settings-533",
                "core-436",
                "fah-manage-settings-560",
                "fah-work-171",
                "fah-manage-settings-534",
                "fah-docs-62",
                "fah-manage-settings-539",
                "core-458",
                "fah-manage-settings-538",
                "fah-docs-60",
                "fah-manage-settings-541",
                "fah-connection-33",
                "fah-manage-settings-549",
                "core-461",
                "fah-manage-settings-552",
                "fah-docs-61",
                "fah-manage-settings-543",
                "core-463",
                "fah-manage-settings-557",
                "core-462",
                "fah-manage-settings-558",
                "core-464",
                "fah-manage-settings-572",
                "fah-manage-settings-535",
                "fah-manage-settings-544",
                "fah-shell-90",
                "fah-manage-settings-545",
                "fah-verify-88",
                "fah-manage-settings-547",
                "fah-console-71",
                "fah-manage-settings-550",
                "core-465",
                "fah-manage-settings-578",
                "fah-work-176",
                "fah-manage-settings-561",
                "core-467",
                "fah-manage-settings-579",
                "fah-work-172",
                "fah-manage-settings-555",
                "core-466",
                "fah-manage-settings-580",
                "fah-work-178",
                "fah-manage-settings-563",
                "fah-console-70",
                "fah-manage-settings-551",
                "fah-shell-92",
                "fah-manage-settings-553",
                "core-468",
                "fah-manage-settings-583",
                "fah-shell-91",
                "fah-manage-settings-554",
                "fah-docs-63",
                "fah-manage-settings-562",
                "fah-console-72",
                "fah-manage-settings-565",
                "core-469",
                "fah-manage-settings-585",
                "fah-work-148",
                "fah-manage-settings-556",
                "fah-manage-settings-567",
                "fah-manage-settings-568",
                "fah-work-180",
                "fah-manage-settings-564",
                "core-470",
                "fah-manage-settings-584",
                "fah-console-73",
                "fah-manage-settings-571",
                "fah-connection-35",
                "fah-manage-settings-588",
                "fah-work-181",
                "fah-manage-settings-566",
                "fah-verify-85",
                "fah-manage-settings-569",
                "fah-shell-93",
                "fah-manage-settings-573",
                "core-472",
                "fah-manage-settings-596",
                "core-473",
                "fah-manage-settings-599",
                "fah-work-183",
                "fah-manage-settings-574",
                "fah-connection-36",
                "fah-manage-settings-597",
                "fah-verify-90",
                "fah-manage-settings-570",
                "core-475",
                "fah-manage-settings-606",
                "fah-work-174",
                "fah-manage-settings-577",
                "fah-verify-91",
                "fah-manage-settings-581",
                "fah-shell-94",
                "fah-manage-settings-586",
                "fah-verify-89",
                "fah-manage-settings-582",
                "fah-shell-95",
                "fah-manage-settings-587",
                "fah-docs-64",
                "fah-manage-settings-589",
                "fah-console-75",
                "fah-manage-settings-604",
                "fah-work-184",
                "fah-manage-settings-590",
                "core-474",
                "fah-manage-settings-607",
                "fah-shell-96",
                "fah-manage-settings-592",
                "fah-connection-37",
                "fah-manage-settings-611",
                "core-476",
                "fah-manage-settings-612",
                "fah-docs-65",
                "fah-manage-settings-594",
                "fah-verify-94",
                "fah-manage-settings-613",
                "core-477",
                "fah-manage-settings-614",
                "fah-manage-settings-575",
                "fah-manage-settings-601",
                "fah-work-185",
                "fah-manage-settings-595",
                "core-478",
                "fah-manage-settings-617",
                "fah-verify-92",
                "fah-manage-settings-593",
                "fah-docs-66",
                "fah-manage-settings-609",
                "fah-connection-38",
                "fah-manage-settings-610",
                "core-479",
                "fah-manage-settings-618",
                "fah-work-186",
                "fah-manage-settings-608",
                "fah-shell-97",
                "fah-manage-settings-603",
                "fah-work-191",
                "fah-manage-settings-630",
                "fah-verify-65b",
                "fah-manage-settings-598",
                "core-481",
                "fah-manage-settings-621",
                "core-480",
                "fah-manage-settings-622",
                "fah-work-190",
                "fah-manage-settings-623",
                "fah-work-187",
                "fah-manage-settings-615",
                "fah-verify-93",
                "fah-manage-settings-602",
                "fah-work-188",
                "fah-manage-settings-624",
                "core-482",
                "fah-manage-settings-627",
                "fah-console-76",
                "fah-manage-settings-626",
                "fah-manage-settings-616",
                "fah-manage-settings-619",
                "fah-verify-95",
                "fah-manage-settings-620",
                "fah-work-177",
                "fah-manage-settings-625",
                "core-483",
                "fah-manage-settings-633",
                "core-484",
                "fah-manage-settings-634",
                "fah-connection-39",
                "fah-manage-settings-640",
                "fah-connection-26",
                "fah-manage-settings-642",
                "fah-connection-28",
                "fah-manage-settings-641",
                "core-486",
                "fah-manage-settings-648",
                "fah-shell-100",
                "fah-manage-settings-636",
                "core-485",
                "fah-manage-settings-649",
                "fah-shell-99",
                "fah-manage-settings-628",
                "core-487",
                "fah-manage-settings-657",
                "fah-work-189",
                "fah-manage-settings-631",
                "fah-docs-67",
                "fah-manage-settings-644",
                "fah-console-77",
                "fah-manage-settings-643",
                "fah-connection-40",
                "fah-manage-settings-656",
                "fah-work-193",
                "fah-manage-settings-651",
                "fah-shell-98",
                "fah-manage-settings-629",
                "fah-docs-56",
                "fah-manage-settings-645",
                "core-488",
                "fah-manage-settings-664",
                "fah-work-192",
                "fah-manage-settings-638",
                "fah-shell-75",
                "fah-manage-settings-647",
                "fah-work-194",
                "fah-manage-settings-655",
                "fah-console-74",
                "fah-manage-settings-659",
                "fah-docs-68",
                "fah-manage-settings-661",
                "fah-shell-76",
                "fah-manage-settings-650",
                "fah-shell-104",
                "fah-manage-settings-667",
                "fah-shell-101",
                "fah-manage-settings-646",
                "core-489",
                "fah-manage-settings-673",
                "fah-work-195",
                "fah-manage-settings-658",
                "fah-shell-102",
                "fah-manage-settings-653",
                "core-490",
                "fah-manage-settings-674",
                "fah-console-78",
                "fah-manage-settings-663",
                "core-494",
                "fah-manage-settings-688",
                "fah-verify-97",
                "fah-manage-settings-654",
                "fah-shell-103",
                "fah-manage-settings-662",
                "fah-manage-settings-652",
                "fah-manage-settings-665",
                "fah-manage-settings-632",
                "fah-manage-settings-666",
                "core-491",
                "fah-manage-settings-689",
                "fah-work-197",
                "fah-manage-settings-670",
                "fah-verify-98",
                "fah-manage-settings-669",
                "fah-console-82",
                "fah-manage-settings-696",
                "fah-work-179",
                "fah-manage-settings-681",
                "fah-connection-41",
                "fah-manage-settings-687",
                "fah-console-79",
                "fah-manage-settings-668",
                "fah-manage-settings-676",
                "fah-manage-settings-677",
                "fah-work-198",
                "fah-manage-settings-671",
                "core-497",
                "fah-manage-settings-691",
                "fah-manage-settings-679",
                "fah-manage-settings-680",
                "fah-verify-96",
                "fah-manage-settings-678",
                "fah-console-80",
                "fah-manage-settings-684",
                "core-496",
                "fah-manage-settings-692",
                "core-495",
                "fah-manage-settings-693",
                "fah-shell-105",
                "fah-manage-settings-686",
                "core-499",
                "fah-manage-settings-697",
                "core-498",
                "fah-manage-settings-698",
                "fah-connection-42",
                "fah-manage-settings-700",
                "core-500",
                "fah-manage-settings-701",
                "fah-docs-69",
                "fah-manage-settings-705",
                "fah-verify-100",
                "fah-manage-settings-690",
                "fah-shell-106",
                "fah-manage-settings-694",
                "fah-shell-109",
                "fah-manage-settings-702",
                "fah-verify-99",
                "fah-manage-settings-683",
                "fah-docs-70",
                "fah-manage-settings-706",
                "core-501",
                "fah-manage-settings-713",
                "fah-connection-43",
                "fah-manage-settings-712",
                "fah-work-199",
                "fah-manage-settings-675",
                "fah-shell-110",
                "fah-manage-settings-709",
                "core-502",
                "fah-manage-settings-723",
                "fah-verify-101",
                "fah-manage-settings-695",
                "core-503",
                "fah-manage-settings-728",
                "fah-connection-44",
                "fah-manage-settings-716",
                "fah-verify-103",
                "fah-manage-settings-703",
                "fah-work-204",
                "fah-manage-settings-704",
                "fah-console-83",
                "fah-manage-settings-717",
                "fah-shell-111",
                "fah-manage-settings-714",
                "fah-work-207",
                "fah-manage-settings-734",
                "fah-work-205",
                "fah-manage-settings-707",
                "fah-verify-102",
                "fah-manage-settings-715",
                "fah-docs-71",
                "fah-manage-settings-718",
                "fah-console-84",
                "fah-manage-settings-722",
                "fah-manage-settings-720",
                "fah-manage-settings-724",
                "fah-work-201",
                "fah-manage-settings-725",
                "fah-work-206",
                "fah-manage-settings-727",
                "fah-docs-72",
                "fah-manage-settings-729",
                "core-504",
                "fah-manage-settings-730",
                "core-506",
                "fah-manage-settings-739",
                "fah-work-209",
                "fah-manage-settings-732",
                "fah-connection-46",
                "fah-manage-settings-735",
                "fah-console-85",
                "fah-manage-settings-736",
                "core-505",
                "fah-manage-settings-740",
                "fah-shell-114",
                "fah-manage-settings-737",
                "fah-verify-105",
                "fah-manage-settings-738",
                "fah-shell-115",
                "fah-manage-settings-741",
                "fah-shell-112",
                "fah-manage-settings-747",
                "fah-docs-77",
                "fah-manage-settings-748",
                "fah-work-208",
                "fah-manage-settings-749",
                "core-507",
                "fah-manage-settings-751",
                "fah-shell-113",
                "fah-manage-settings-752",
                "fah-work-202",
                "fah-manage-settings-753",
                "fah-verify-113",
                "fah-manage-settings-754",
                "fah-manage-settings-750",
                "fah-manage-settings-756",
                "fah-manage-settings-731",
                "fah-manage-settings-757",
                "fah-connection-45",
                "fah-manage-settings-760",
                "core-508",
                "fah-manage-settings-763",
                "fah-console-86",
                "fah-manage-settings-761",
                "fah-docs-73",
                "fah-manage-settings-764",
                "core-509",
                "fah-manage-settings-762",
                "fah-work-211",
                "fah-manage-settings-765",
                "fah-work-210",
                "fah-manage-settings-758",
                "core-520",
                "fah-manage-settings-768",
                "fah-verify-115",
                "fah-manage-settings-772",
                "fah-work-219",
                "fah-manage-settings-769",
                "core-522",
                "fah-manage-settings-770",
                "fah-work-222",
                "fah-manage-settings-773",
                "fah-work-220",
                "fah-manage-settings-775",
                "core-525",
                "fah-manage-settings-778",
                "fah-work-221",
                "fah-manage-settings-779",
                "fah-manage-settings-777",
                "fah-manage-settings-780",
                "fah-work-223",
                "fah-manage-settings-781",
                "core-521",
                "fah-manage-settings-771",
                "fah-console-91",
                "fah-manage-settings-782",
                "fah-shell-123",
                "fah-manage-settings-783",
                "fah-connection-51",
                "fah-manage-settings-785",
                "core-528",
                "fah-manage-settings-786",
                "core-531",
                "fah-manage-settings-787",
                "fah-manage-settings-788",
                "fah-manage-settings-789",
                "fah-verify-116",
                "fah-manage-settings-776",
                "fah-work-224",
                "fah-manage-settings-784",
                "core-532",
                "fah-manage-settings-791",
                "fah-console-92",
                "fah-manage-settings-792",
                "fah-docs-78",
                "fah-manage-settings-793",
                "fah-connection-52",
                "fah-manage-settings-796",
                "fah-docs-79",
                "fah-manage-settings-794",
                "fah-docs-80",
                "fah-manage-settings-797",
                "fah-console-93",
                "fah-manage-settings-799",
                "fah-shell-125",
                "fah-manage-settings-801",
                "fah-shell-124",
                "fah-manage-settings-802",
                "core-537",
                "fah-manage-settings-804",
                "core-535",
                "fah-manage-settings-806",
                "core-546",
                "fah-manage-settings-808",
                "core-547",
                "fah-manage-settings-809",
                "core-548",
                "fah-manage-settings-810",
                "core-549",
                "fah-manage-settings-811",
                "fah-manage-settings-814",
                "fah-manage-settings-815",
                "fah-manage-settings-816",
                "fah-manage-settings-817",
            },
        )
        # P4 cleanup: merged-enabled channels are audit records now.
        for merged_channel in (
            "core-197",
            "core-206",
            "core-310",
            "fah-shell-25",
            "fah-work-21",
            "fah-work-37",
            "fah-work-38",
            "fah-work-39",
            "fah-work-40",
            "fah-manage-settings-64",
            "fah-docs-28",
        ):
            self.assertFalse(POLICIES[merged_channel].enabled, merged_channel)
        # P5 cleanup: closed/merged-enabled channels are audit records now.
        for closed_channel in (
            "core-260",
            "core-262",
            "fah-manage-settings-66",
        ):
            self.assertFalse(POLICIES[closed_channel].enabled, closed_channel)
        # P6 cleanup: merged-enabled channels are audit records now.
        for merged_channel in (
            "fah-verify-17",
            "fah-manage-settings-68",
        ):
            self.assertFalse(POLICIES[merged_channel].enabled, merged_channel)
        # P7 cleanup: merged-enabled self-channel is an audit record now.
        self.assertFalse(POLICIES["fah-manage-settings-69"].enabled)
        # P10 cleanup: merged-enabled channels are audit records now.
        for merged_channel in (
            "core-272",
            "fah-console-40",
            "fah-manage-settings-72",
        ):
            self.assertFalse(POLICIES[merged_channel].enabled, merged_channel)
        # P11 cleanup: merged-enabled channels are audit records now.
        for merged_channel in (
            "core-308",
            "fah-core-312",
            "fah-core-316",
            "fah-core-319",
            "fah-docs-29",
            "fah-verify-25",
            "fah-work-49",
            "fah-manage-settings-73",
        ):
            self.assertFalse(POLICIES[merged_channel].enabled, merged_channel)
        # P12 cleanup: merged-enabled self-channel is an audit record now.
        self.assertFalse(POLICIES["fah-manage-settings-74"].enabled)
        self.assertFalse(POLICIES["fah-shell-1"].enabled)
        self.assertEqual(POLICIES["fah-shell-1"].repository, "free-autonomy-harness/fah-shell")
        self.assertEqual(POLICIES["fah-shell-1"].base_ref, "main")
        self.assertEqual(POLICIES["fah-shell-1"].pr, 1)
        self.assertEqual(POLICIES["fah-shell-1"].native_checks, ("unit",))
        self.assertIsNone(POLICIES["fah-shell-1"].issue)
        self.assertEqual(POLICIES["fah-shell-2"].pr, 2)
        self.assertEqual(POLICIES["fah-shell-2"].base_ref, "main")
        self.assertIsNone(POLICIES["fah-shell-2"].issue)
        self.assertFalse(POLICIES["fah-docs-1"].enabled)
        self.assertEqual(POLICIES["fah-docs-1"].native_checks, ("docs",))
        self.assertIsNone(POLICIES["fah-docs-1"].issue)
        self.assertEqual(POLICIES["harness-work-8"].pr, 8)
        self.assertEqual(POLICIES["harness-work-8"].native_checks, ("test",))
        self.assertIsNone(POLICIES["harness-work-8"].issue)
        self.assertFalse(POLICIES["harness-work-9"].enabled)
        self.assertEqual(
            POLICIES["harness-work-9"].repository,
            "free-autonomy-harness/harness-work",
        )
        self.assertEqual(POLICIES["harness-work-9"].base_ref, "main")
        self.assertEqual(
            POLICIES["harness-work-9"].head_ref, "fix/test-user-request-ledger"
        )
        self.assertEqual(POLICIES["harness-work-9"].pr, 9)
        self.assertEqual(POLICIES["harness-work-9"].native_checks, ("test",))
        self.assertIsNone(POLICIES["harness-work-9"].issue)
        self.assertIsNone(POLICIES["harness-work-9"].issue_repo)
        self.assertEqual(
            POLICIES["harness-work-9"].allowed_paths,
            (
                "scripts/test_user.py",
                "scripts/test_user_requests.py",
                "tests/test_test_user.py",
                "tests/test_test_user_requests.py",
                ".github/workflows/test-user.yml",
                "docs/agent-guide.md",
            ),
        )
        self.assertFalse(POLICIES["core-233"].enabled)
        self.assertEqual(
            POLICIES["core-233"].repository,
            "free-autonomy-harness/fah-core",
        )
        self.assertEqual(
            POLICIES["core-233"].allowed_paths,
            (
                "targets/fah-docs.yml",
                "targets/fah-shell.yml",
                "tests/test_targets.py",
            ),
        )
        self.assertEqual(
            POLICIES["core-238"].allowed_paths,
            (
                "scripts/common.py",
                "scripts/dispatch.py",
                "scripts/health.py",
                "tests/test_active_issue_progress.py",
                "tests/test_dispatch_subissues.py",
                "tests/test_health_closed_queue.py",
            ),
        )
        self.assertEqual(POLICIES["core-238"].issue, 223)
        self.assertEqual(POLICIES["core-239"].issue, 194)
        self.assertEqual(
            POLICIES["core-239"].issue_repo,
            "free-autonomy-harness/fah-core",
        )
        self.assertEqual(POLICIES["core-239"].pr, 239)
        self.assertEqual(POLICIES["core-239"].head_ref, "harness/issue-194")
        self.assertEqual(
            POLICIES["core-239"].allowed_paths,
            (
                ".github/workflows/chronicle.yml",
                ".github/workflows/publish.yml",
                ".github/workflows/scaffold.yml",
                "deploy/scaffold.py",
                "publish/deploy.py",
                "publish/pr.py",
                "publish/revert.py",
                "publish/run.py",
                "scripts/chronicle.py",
                "scripts/common.py",
                "scripts/premerge_gate.py",
                "targets/core.yml",
                "tests/test_chronicle.py",
                "tests/test_common.py",
                "tests/test_flow.py",
                "tests/test_guard.py",
                "tests/test_premerge_direct_review.py",
                "tests/test_premerge_gate.py",
                "tests/test_premerge_gate_integration.py",
                "tests/test_premerge_hardening_integration.py",
                "tests/test_publish.py",
                "tests/test_scaffold.py",
                "tests/test_update_branch.py",
            ),
        )
        self.assertEqual(len(POLICIES["core-239"].allowed_paths or ()), 23)
        self.assertEqual(POLICIES["core-240"].pr, 240)
        self.assertIsNone(POLICIES["core-240"].issue)
        self.assertEqual(len(POLICIES["core-240"].allowed_paths or ()), 5)
        self.assertFalse(POLICIES["fah-verify-native-4"].enabled)
        self.assertEqual(POLICIES["fah-verify-native-4"].pr, 4)
        self.assertEqual(POLICIES["fah-verify-native-4"].head_ref, "harness/issue-2-native")
        self.assertEqual(len(POLICIES["fah-verify-native-4"].allowed_paths or ()), 6)
        self.assertFalse(POLICIES["fah-verify-legacy-6"].enabled)
        self.assertEqual(POLICIES["fah-verify-legacy-6"].pr, 6)
        self.assertEqual(POLICIES["fah-verify-legacy-6"].issue, 2)
        self.assertEqual(
            POLICIES["fah-verify-legacy-6"].allowed_paths,
            ("scripts/meta_review.py", "tests/test_meta_review.py"),
        )
        self.assertFalse(POLICIES["fah-verify-1"].enabled)
        self.assertEqual(POLICIES["fah-verify-1"].pr, 7)
        self.assertEqual(POLICIES["fah-verify-1"].head_ref, "harness/issue-2-manual-rebased")
        self.assertEqual(len(POLICIES["fah-verify-1"].allowed_paths or ()), 6)
        oauth = POLICIES["oauth-worker-tool-1"]
        self.assertFalse(oauth.enabled)
        self.assertEqual(
            oauth.repository, "free-autonomy-harness/dev-oauth"
        )
        self.assertEqual(oauth.base_ref, "main")
        self.assertEqual(oauth.head_ref, "feat/server-oauth-worker")
        self.assertEqual(oauth.pr, 1)
        self.assertEqual(oauth.native_checks, ("test",))
        self.assertIsNone(oauth.issue)
        self.assertIsNone(oauth.issue_repo)
        self.assertEqual(
            oauth.allowed_paths,
            (
                ".github/workflows/ci.yml",
                ".gitignore",
                "README.md",
                "package.json",
                "test/worker.test.js",
                "worker.js",
                "wrangler.toml",
            ),
        )
        oauth2 = POLICIES["oauth-worker-tool-2"]
        self.assertFalse(oauth2.enabled)
        self.assertEqual(
            oauth2.repository, "free-autonomy-harness/dev-oauth"
        )
        self.assertEqual(oauth2.base_ref, "main")
        self.assertEqual(oauth2.head_ref, "feat/deploy-hardening-rebased")
        self.assertEqual(oauth2.pr, 3)
        self.assertEqual(oauth2.native_checks, ("test",))
        self.assertIsNone(oauth2.issue)
        self.assertIsNone(oauth2.issue_repo)
        self.assertEqual(
            oauth2.allowed_paths,
            (
                ".github/workflows/ci.yml",
                "README.md",
                "test/config.test.js",
                "wrangler.toml",
            ),
        )
        manage_settings = POLICIES["fah-manage-settings-2"]
        self.assertFalse(manage_settings.enabled)
        self.assertEqual(
            manage_settings.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(manage_settings.base_ref, "main")
        self.assertEqual(
            manage_settings.head_ref, "fix/repo-template-fail-closed"
        )
        self.assertEqual(manage_settings.pr, 2)
        self.assertEqual(manage_settings.native_checks, ("test",))
        self.assertIsNone(manage_settings.issue)
        self.assertIsNone(manage_settings.issue_repo)
        self.assertEqual(
            manage_settings.allowed_paths,
            (
                ".github/workflows/repo-new.yml",
                "README.md",
                "scripts/repo_bootstrap.py",
                "tests/test_repo_bootstrap.py",
            ),
        )
        operational = POLICIES["fah-manage-settings-operational-5"]
        self.assertFalse(operational.enabled)
        self.assertEqual(operational.pr, 5)
        self.assertEqual(operational.head_ref, "manual/bootstrap-verify-reviewer")
        self.assertEqual(
            operational.allowed_paths,
            (
                ".github/workflows/manual-dev-merge.yml",
                "manual-dev-channels.yml",
                "scripts/manual_dev_merge.py",
                "tests/test_manual_dev_merge.py",
            ),
        )
        merger_fix = POLICIES["fah-manage-settings-6"]
        self.assertFalse(merger_fix.enabled)
        self.assertEqual(merger_fix.pr, 6)
        self.assertEqual(
            merger_fix.allowed_paths,
            (
                "manual-dev-channels.yml",
                "scripts/manual_dev_merge.py",
                "tests/test_manual_dev_merge.py",
            ),
        )
        memory = POLICIES["fah-shell-memory-3"]
        self.assertFalse(memory.enabled)
        self.assertEqual(memory.repository, "free-autonomy-harness/fah-shell")
        self.assertEqual(memory.base_ref, "main")
        self.assertEqual(memory.pr, 3)
        self.assertEqual(memory.head_ref, "manual/memory-rebased-real")
        self.assertEqual(memory.native_checks, ("unit",))
        self.assertIsNone(memory.issue)
        self.assertIsNone(memory.issue_repo)
        self.assertEqual(
            memory.allowed_paths,
            (
                ".github/workflows/memory-facts.yml",
                "README.md",
                "scripts/extract_lesson.py",
                "scripts/publish_lessons.py",
                "scripts/shell_support.py",
                "scripts/structured_memory.py",
                "tests/test_extract_lesson.py",
                "tests/test_memory_workflow.py",
                "tests/test_publish_lessons.py",
                "tests/test_shell_support.py",
                "tests/test_structured_memory.py",
            ),
        )
        self.assertEqual(len(memory.allowed_paths or ()), 11)
        memory_part1 = POLICIES["fah-shell-memory-part1"]
        self.assertFalse(memory_part1.enabled)
        self.assertEqual(
            memory_part1.repository, "free-autonomy-harness/fah-shell"
        )
        self.assertEqual(memory_part1.base_ref, "main")
        self.assertEqual(memory_part1.pr, 5)
        self.assertEqual(memory_part1.head_ref, "manual/memory-part1-rebased")
        self.assertEqual(memory_part1.native_checks, ("unit",))
        self.assertIsNone(memory_part1.issue)
        self.assertIsNone(memory_part1.issue_repo)
        self.assertEqual(
            memory_part1.allowed_paths,
            (
                ".github/workflows/memory-facts.yml",
                "README.md",
                "scripts/extract_lesson.py",
                "scripts/publish_lessons.py",
                "scripts/shell_support.py",
                "scripts/structured_memory.py",
            ),
        )
        self.assertEqual(len(memory_part1.allowed_paths or ()), 6)
        memory_a = POLICIES["fah-shell-memory-a"]
        self.assertFalse(memory_a.enabled)
        self.assertEqual(memory_a.repository, "free-autonomy-harness/fah-shell")
        self.assertEqual(memory_a.base_ref, "main")
        self.assertEqual(memory_a.pr, 7)
        self.assertEqual(memory_a.head_ref, "manual/memory-a-structured")
        self.assertEqual(memory_a.native_checks, ("unit",))
        self.assertIsNone(memory_a.issue)
        self.assertIsNone(memory_a.issue_repo)
        self.assertEqual(
            memory_a.allowed_paths,
            (
                "README.md",
                "scripts/shell_support.py",
                "scripts/structured_memory.py",
                "tests/test_shell_support.py",
                "tests/test_structured_memory.py",
            ),
        )
        self.assertEqual(len(memory_a.allowed_paths or ()), 5)
        memory_b = POLICIES["fah-shell-memory-b"]
        self.assertFalse(memory_b.enabled)
        self.assertEqual(memory_b.repository, "free-autonomy-harness/fah-shell")
        self.assertEqual(memory_b.base_ref, "main")
        self.assertEqual(memory_b.pr, 10)
        self.assertEqual(memory_b.head_ref, "manual/memory-b-rebased2")
        self.assertEqual(memory_b.native_checks, ("unit",))
        self.assertIsNone(memory_b.issue)
        self.assertIsNone(memory_b.issue_repo)
        self.assertEqual(
            memory_b.allowed_paths,
            (
                "scripts/extract_lesson.py",
                "scripts/publish_lessons.py",
                "tests/test_extract_lesson.py",
                "tests/test_publish_lessons.py",
            ),
        )
        self.assertEqual(len(memory_b.allowed_paths or ()), 4)
        memory_c = POLICIES["fah-shell-memory-c"]
        self.assertFalse(memory_c.enabled)
        self.assertEqual(memory_c.repository, "free-autonomy-harness/fah-shell")
        self.assertEqual(memory_c.base_ref, "main")
        self.assertEqual(memory_c.pr, 11)
        self.assertEqual(memory_c.head_ref, "manual/memory-c-rebased2")
        self.assertEqual(memory_c.native_checks, ("unit",))
        self.assertIsNone(memory_c.issue)
        self.assertIsNone(memory_c.issue_repo)
        self.assertEqual(
            memory_c.allowed_paths,
            (
                ".github/workflows/memory-facts.yml",
                "scripts/extract_lesson.py",
                "scripts/publish_lessons.py",
                "tests/test_extract_lesson.py",
                "tests/test_memory_workflow.py",
                "tests/test_publish_lessons.py",
            ),
        )
        self.assertEqual(len(memory_c.allowed_paths or ()), 6)
        policy_self16 = POLICIES["fah-manage-settings-16"]
        self.assertFalse(policy_self16.enabled)
        self.assertEqual(
            policy_self16.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self16.base_ref, "main")
        self.assertEqual(policy_self16.head_ref, "chore/policy-memory-bc")
        self.assertEqual(policy_self16.pr, 16)
        self.assertEqual(policy_self16.native_checks, ("test",))
        self.assertIsNone(policy_self16.issue)
        self.assertIsNone(policy_self16.issue_repo)
        self.assertEqual(
            policy_self16.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )
        policy_self19 = POLICIES["fah-manage-settings-19"]
        self.assertFalse(policy_self19.enabled)
        self.assertEqual(
            policy_self19.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self19.base_ref, "main")
        self.assertEqual(policy_self19.head_ref, "chore/policy-shell11-6paths")
        self.assertEqual(policy_self19.pr, 19)
        self.assertEqual(policy_self19.native_checks, ("test",))
        self.assertIsNone(policy_self19.issue)
        self.assertIsNone(policy_self19.issue_repo)
        self.assertEqual(
            policy_self19.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )
        docs_heads = {
            1: "split2/c1-guides-a",
            2: "split2/c2-on-main",
            3: "split2/c3-final",
            4: "split2/c4-final",
            5: "split2/c5-final",
            6: "split2/c6-runbook-b",
            7: "split2/c7-tooling",
        }
        for index, head_ref in docs_heads.items():
            chunk = POLICIES[f"fah-docs-split2-c{index}"]
            self.assertFalse(chunk.enabled)
            self.assertEqual(chunk.repository, "free-autonomy-harness/fah-docs")
            self.assertEqual(chunk.base_ref, "main")
            # C2 was rebased onto main and recreated as PR #9 (old stacked #3
            # closed); C3 was likewise rebased onto main as PR #11 (old #10
            # closed).
            self.assertEqual(chunk.pr, {2: 9, 3: 11, 4: 12, 5: 13}.get(index, index + 1))
            self.assertEqual(chunk.head_ref, head_ref)
            self.assertEqual(
                chunk.native_checks, ("docs",) if index == 7 else ("test",)
            )
            self.assertIsNone(chunk.issue)
            self.assertIsNone(chunk.issue_repo)
        self.assertEqual(POLICIES["fah-docs-split2-c7"].native_checks, ("docs",))
        self.assertEqual(POLICIES["fah-docs-split2-c1"].native_checks, ("test",))
        self.assertEqual(
            POLICIES["fah-docs-split2-c1"].allowed_paths,
            (
                ".github/workflows/ci.yml",
                "guides/agent-guide-core.md",
                "guides/agent-guide-manage-settings.md",
                "guides/agent-guide-verify.md",
                "guides/agent-guide-work.md",
                "guides/security.md",
                "guides/spec-flow.md",
            ),
        )
        self.assertEqual(len(POLICIES["fah-docs-split2-c1"].allowed_paths or ()), 7)
        labcheck = POLICIES["fah-shell-labcheck-4"]
        self.assertFalse(labcheck.enabled)
        self.assertEqual(labcheck.repository, "free-autonomy-harness/fah-shell")
        self.assertEqual(labcheck.pr, 4)
        self.assertEqual(labcheck.head_ref, "fix/lab-check-judge-env")
        self.assertEqual(labcheck.native_checks, ("unit",))
        self.assertEqual(
            labcheck.allowed_paths,
            (
                "README.md",
                "scripts/harness2_install_check.py",
                "scripts/harness2_lab.sh",
                "tests/test_harness2_lab_workflow.py",
            ),
        )
        gitleaks = POLICIES["harness-work-10"]
        self.assertFalse(gitleaks.enabled)
        self.assertEqual(gitleaks.pr, 10)
        self.assertEqual(
            gitleaks.allowed_paths,
            (
                ".github/workflows/agent.yml",
                "scripts/gitleaks_scan.py",
                "tests/test_gitleaks_gate.py",
            ),
        )
        test_user_concurrency = POLICIES["harness-work-11"]
        self.assertFalse(test_user_concurrency.enabled)
        self.assertEqual(
            test_user_concurrency.repository,
            "free-autonomy-harness/harness-work",
        )
        self.assertEqual(test_user_concurrency.base_ref, "main")
        self.assertEqual(test_user_concurrency.pr, 11)
        self.assertEqual(
            test_user_concurrency.head_ref, "fix/test-user-concurrency-rebased"
        )
        self.assertEqual(test_user_concurrency.native_checks, ("test",))
        self.assertIsNone(test_user_concurrency.issue)
        self.assertIsNone(test_user_concurrency.issue_repo)
        self.assertEqual(
            test_user_concurrency.allowed_paths,
            (
                ".github/workflows/test-user.yml",
                "docs/agent-guide.md",
                "tests/test_test_user_requests.py",
            ),
        )
        self.assertEqual(len(test_user_concurrency.allowed_paths or ()), 3)
        truncation = POLICIES["fah-verify-8"]
        self.assertFalse(truncation.enabled)
        self.assertEqual(truncation.pr, 8)
        self.assertEqual(len(truncation.allowed_paths or ()), 8)
        self.assertIn("scripts/meta_review.py", truncation.allowed_paths or ())
        verify_budget = POLICIES["fah-verify-budget"]
        self.assertFalse(verify_budget.enabled)
        self.assertEqual(
            verify_budget.repository, "free-autonomy-harness/fah-verify"
        )
        self.assertEqual(verify_budget.base_ref, "main")
        self.assertEqual(verify_budget.head_ref, "fix/verify-budget-final")
        self.assertEqual(verify_budget.pr, 9)
        self.assertEqual(verify_budget.native_checks, ("test",))
        self.assertIsNone(verify_budget.issue)
        self.assertIsNone(verify_budget.issue_repo)
        self.assertEqual(
            verify_budget.allowed_paths,
            (
                "README.md",
                "docs/agent-guide.md",
                "scripts/meta_review.py",
                "tests/test_meta_review.py",
            ),
        )
        policy_self = POLICIES["fah-manage-settings-7"]
        self.assertFalse(policy_self.enabled)
        self.assertEqual(policy_self.pr, 7)
        self.assertEqual(
            policy_self.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )
        policy_self14 = POLICIES["fah-manage-settings-14"]
        self.assertFalse(policy_self14.enabled)
        self.assertEqual(policy_self14.pr, 14)
        self.assertEqual(
            policy_self14.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )
        policy_self13 = POLICIES["fah-manage-settings-13"]
        self.assertFalse(policy_self13.enabled)
        self.assertEqual(policy_self13.pr, 13)
        self.assertEqual(
            policy_self13.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )
        policy_self8 = POLICIES["fah-manage-settings-8"]
        self.assertFalse(policy_self8.enabled)
        self.assertEqual(policy_self8.pr, 8)
        self.assertEqual(
            policy_self8.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )
        policy_self9 = POLICIES["fah-manage-settings-9"]
        self.assertFalse(policy_self9.enabled)
        self.assertEqual(
            policy_self9.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self9.base_ref, "main")
        self.assertEqual(policy_self9.head_ref, "chore/policy-memory-split")
        self.assertEqual(policy_self9.pr, 9)
        self.assertEqual(policy_self9.native_checks, ("test",))
        self.assertIsNone(policy_self9.issue)
        self.assertIsNone(policy_self9.issue_repo)
        self.assertEqual(
            policy_self9.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )
        policy_self10 = POLICIES["fah-manage-settings-10"]
        self.assertFalse(policy_self10.enabled)
        self.assertEqual(
            policy_self10.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self10.base_ref, "main")
        self.assertEqual(policy_self10.head_ref, "chore/policy-c3-budget-final")
        self.assertEqual(policy_self10.pr, 11)
        self.assertEqual(policy_self10.native_checks, ("test",))
        self.assertIsNone(policy_self10.issue)
        self.assertIsNone(policy_self10.issue_repo)
        self.assertEqual(
            policy_self10.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )
        policy_self12 = POLICIES["fah-manage-settings-12"]
        self.assertFalse(policy_self12.enabled)
        self.assertEqual(
            policy_self12.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self12.base_ref, "main")
        self.assertEqual(
            policy_self12.head_ref, "chore/policy-memory-testuser-final"
        )
        self.assertEqual(policy_self12.pr, 12)
        self.assertEqual(policy_self12.native_checks, ("test",))
        self.assertIsNone(policy_self12.issue)
        self.assertIsNone(policy_self12.issue_repo)
        self.assertEqual(
            policy_self12.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )
        self.assertFalse(POLICIES["fah-verify-1"].enabled)
        self.assertFalse(POLICIES["fah-manage-settings-operational-5"].enabled)
        self.assertFalse(POLICIES["fah-docs-1"].enabled)
        self.assertEqual(
            POLICIES["fah-docs-split2-c2"].allowed_paths,
            (
                "architecture/architecture.md",
                "guides/bootstrap.md",
                "operations/operations.md",
            ),
        )
        self.assertEqual(
            POLICIES["fah-docs-split2-c3"].allowed_paths,
            ("guides/CAPABILITIES.md",),
        )
        self.assertEqual(
            POLICIES["fah-docs-split2-c4"].allowed_paths,
            ("guides/CAPABILITIES.md",),
        )
        self.assertEqual(
            POLICIES["fah-docs-split2-c5"].allowed_paths,
            ("runbooks/operator-runbook.md",),
        )
        self.assertEqual(
            POLICIES["fah-docs-split2-c6"].allowed_paths,
            ("runbooks/operator-runbook.md",),
        )
        self.assertEqual(
            POLICIES["fah-docs-split2-c7"].allowed_paths,
            (
                ".github/workflows/ci.yml",
                ".github/workflows/test.yml",
                ".gitignore",
                "README.md",
                "scripts/check_docs.py",
                "tests/test_check_docs.py",
            ),
        )
        self.assertEqual(len(POLICIES["fah-docs-split2-c7"].allowed_paths or ()), 6)
        producer = POLICIES["core-241"]
        self.assertFalse(producer.enabled)
        self.assertEqual(producer.pr, 241)
        self.assertEqual(producer.head_ref, "feat/verify-pr-producer")
        self.assertEqual(
            producer.allowed_paths,
            (
                ".github/workflows/verify-pr.yml",
                "scripts/verify_pr.py",
                "targets/core.yml",
                "tests/test_verify_pr.py",
            ),
        )

        core248 = POLICIES["core-248"]
        self.assertFalse(core248.enabled)
        self.assertEqual(core248.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core248.base_ref, "main")
        self.assertEqual(core248.head_ref, "fix/oauth-target-manifest")
        self.assertEqual(core248.pr, 248)
        self.assertEqual(core248.native_checks, ("test",))
        self.assertIsNone(core248.issue)
        self.assertIsNone(core248.issue_repo)
        self.assertEqual(
            core248.allowed_paths,
            (
                "targets/oauth-worker-tool.yml",
                "tests/test_targets.py",
            ),
        )
        self.assertEqual(len(core248.allowed_paths or ()), 2)

        core249 = POLICIES["core-249"]
        self.assertFalse(core249.enabled)
        self.assertEqual(core249.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core249.base_ref, "main")
        self.assertEqual(core249.head_ref, "fix/chronicle-v2-gaps")
        self.assertEqual(core249.pr, 249)
        self.assertEqual(core249.native_checks, ("test",))
        self.assertIsNone(core249.issue)
        self.assertIsNone(core249.issue_repo)
        self.assertEqual(
            core249.allowed_paths,
            (
                ".github/workflows/chronicle.yml",
                "scripts/chronicle.py",
                "tests/test_chronicle.py",
                "tests/test_chronicle_workflow.py",
            ),
        )
        self.assertEqual(len(core249.allowed_paths or ()), 4)

        core250 = POLICIES["core-250"]
        self.assertFalse(core250.enabled)
        self.assertEqual(core250.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core250.base_ref, "main")
        self.assertEqual(core250.head_ref, "fix/giveup-terminal-guards")
        self.assertEqual(core250.pr, 250)
        self.assertEqual(core250.native_checks, ("test",))
        self.assertIsNone(core250.issue)
        self.assertIsNone(core250.issue_repo)
        self.assertEqual(
            core250.allowed_paths,
            (
                "publish/run.py",
                "scripts/bootstrap_labels.py",
                "scripts/common.py",
                "scripts/dispatch.py",
                "scripts/notify.py",
                "scripts/progress_check.py",
                "scripts/resume.py",
                "tests/test_common.py",
                "tests/test_dispatch_comment_rescue.py",
                "tests/test_dispatch_dry_run.py",
                "tests/test_dispatch_slots.py",
                "tests/test_flow.py",
                "tests/test_freellmapi_llm.py",
                "tests/test_idle_watchdog.py",
                "tests/test_kernel_auto_merge.py",
                "tests/test_merge_summary.py",
                "tests/test_progress_check.py",
                "tests/test_publish.py",
                "tests/test_publish_stagnation.py",
                "tests/test_resume_publish.py",
                "tests/test_safe_exit.py",
            ),
        )
        self.assertEqual(len(core250.allowed_paths or ()), 21)

        core251 = POLICIES["core-251"]
        self.assertFalse(core251.enabled)
        self.assertEqual(core251.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core251.base_ref, "main")
        self.assertEqual(core251.head_ref, "docs/chronicle-canonical-url")
        self.assertEqual(core251.pr, 251)
        self.assertEqual(core251.native_checks, ("test",))
        self.assertIsNone(core251.issue)
        self.assertIsNone(core251.issue_repo)
        self.assertEqual(
            core251.allowed_paths,
            (
                "docs/CAPABILITIES.md",
                "docs/architecture.md",
                "docs/operations.md",
                "scripts/chronicle.py",
            ),
        )
        self.assertEqual(len(core251.allowed_paths or ()), 4)

        core252 = POLICIES["core-252"]
        self.assertFalse(core252.enabled)
        self.assertEqual(core252.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core252.base_ref, "main")
        self.assertEqual(core252.head_ref, "fix/chronicle-robustness")
        self.assertEqual(core252.pr, 252)
        self.assertEqual(core252.native_checks, ("test",))
        self.assertIsNone(core252.issue)
        self.assertIsNone(core252.issue_repo)
        self.assertEqual(
            core252.allowed_paths,
            (
                "scripts/chronicle.py",
                "tests/test_chronicle.py",
            ),
        )
        self.assertEqual(len(core252.allowed_paths or ()), 2)

        core253 = POLICIES["core-253"]
        self.assertFalse(core253.enabled)
        self.assertEqual(core253.repository, "free-autonomy-harness/harness-core")
        self.assertEqual(core253.base_ref, "main")
        self.assertEqual(core253.head_ref, "fix/target-bridge-cleanup")
        self.assertEqual(core253.pr, 253)
        self.assertEqual(core253.native_checks, ("test",))
        self.assertIsNone(core253.issue)
        self.assertIsNone(core253.issue_repo)
        self.assertEqual(
            core253.allowed_paths,
            (
                ".github/workflows/target-register.yml",
                "docs/operator-runbook.md",
                "scripts/common.py",
                "scripts/target_register.py",
                "tests/test_common.py",
                "tests/test_target_register.py",
            ),
        )
        self.assertEqual(len(core253.allowed_paths or ()), 6)

        core254 = POLICIES["core-254"]
        self.assertFalse(core254.enabled)
        self.assertEqual(core254.repository, "free-autonomy-harness/harness-core")
        self.assertEqual(core254.base_ref, "main")
        self.assertEqual(core254.head_ref, "fix/ab-report-quality-followup")
        self.assertEqual(core254.pr, 254)
        self.assertEqual(core254.native_checks, ("test",))
        self.assertIsNone(core254.issue)
        self.assertIsNone(core254.issue_repo)
        self.assertEqual(
            core254.allowed_paths,
            (
                "scripts/ab_report.py",
                "tests/test_ab_report.py",
            ),
        )
        self.assertEqual(len(core254.allowed_paths or ()), 2)

        core255 = POLICIES["core-255"]
        self.assertFalse(core255.enabled)
        self.assertEqual(core255.repository, "free-autonomy-harness/harness-core")
        self.assertEqual(core255.base_ref, "main")
        self.assertEqual(core255.head_ref, "fix/ab-report-validpr")
        self.assertEqual(core255.pr, 255)
        self.assertEqual(core255.native_checks, ("test",))
        self.assertIsNone(core255.issue)
        self.assertIsNone(core255.issue_repo)
        self.assertEqual(
            core255.allowed_paths,
            (
                "scripts/ab_report.py",
                "tests/test_ab_report.py",
            ),
        )
        self.assertEqual(len(core255.allowed_paths or ()), 2)

        core256 = POLICIES["core-256"]
        self.assertFalse(core256.enabled)
        self.assertEqual(core256.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core256.base_ref, "main")
        self.assertEqual(core256.head_ref, "feat/targets-work-manifest")
        self.assertEqual(core256.pr, 256)
        self.assertEqual(core256.native_checks, ("test",))
        self.assertIsNone(core256.issue)
        self.assertIsNone(core256.issue_repo)
        self.assertEqual(
            core256.allowed_paths,
            (
                "targets/work.yml",
                "tests/test_targets.py",
            ),
        )
        self.assertEqual(len(core256.allowed_paths or ()), 2)

        core257 = POLICIES["core-257"]
        self.assertFalse(core257.enabled)
        self.assertEqual(core257.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core257.base_ref, "main")
        self.assertEqual(core257.head_ref, "fix/intake-targeted-issues")
        self.assertEqual(core257.pr, 257)
        self.assertEqual(core257.native_checks, ("test",))
        self.assertIsNone(core257.issue)
        self.assertIsNone(core257.issue_repo)
        self.assertEqual(
            core257.allowed_paths,
            (
                ".github/workflows/dispatch.yml",
                "scripts/dispatch.py",
                "tests/test_active_issue_progress.py",
                "tests/test_dispatch_comment_rescue.py",
                "tests/test_dispatch_dry_run.py",
                "tests/test_dispatch_intake.py",
                "tests/test_dispatch_slots.py",
                "tests/test_dispatch_subissues.py",
                "tests/test_dispatch_triggers.py",
                "tests/test_freellmapi_llm.py",
            ),
        )
        self.assertEqual(len(core257.allowed_paths or ()), 10)

        core258 = POLICIES["core-258"]
        self.assertFalse(core258.enabled)
        self.assertEqual(core258.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core258.base_ref, "main")
        self.assertEqual(core258.head_ref, "prep/rename-fah-names")
        self.assertEqual(core258.pr, 258)
        self.assertEqual(core258.native_checks, ("test",))
        self.assertIsNone(core258.issue)
        self.assertIsNone(core258.issue_repo)
        self.assertEqual(
            core258.allowed_paths,
            (
                ".github/workflows/ab-batch.yml",
                ".github/workflows/chronicle.yml",
                ".github/workflows/daily.yml",
                ".github/workflows/dispatch.yml",
                ".github/workflows/harness-edit.yml",
                ".github/workflows/lessons.yml",
                ".github/workflows/publish.yml",
                ".github/workflows/state.yml",
                ".github/workflows/target-register.yml",
                "README.md",
                "scripts/ab_batch.py",
                "scripts/ab_batch.yml",
                "scripts/audit_autonomy.py",
                "scripts/bootstrap_labels.py",
                "scripts/check_app.py",
                "scripts/chronicle.py",
                "scripts/diary_archive.py",
                "scripts/dispatch.py",
                "scripts/harness_edit.py",
                "scripts/issues_cleanup.py",
                "scripts/migrate_project_parents.py",
                "scripts/probe_budget.py",
                "scripts/project_report.py",
                "scripts/publish_lessons.py",
                "scripts/repo_new.py",
                "scripts/state.py",
                "targets/console.yml",
                "targets/core.yml",
                "targets/work.yml",
                "tests/test_ab_batch.py",
                "tests/test_ab_batch_token.py",
                "tests/test_ab_batch_workflow.py",
                "tests/test_audit_autonomy.py",
                "tests/test_chronicle.py",
                "tests/test_chronicle_workflow.py",
                "tests/test_deploy.py",
                "tests/test_dispatch_comment_rescue.py",
                "tests/test_dispatch_subissues.py",
                "tests/test_freellmapi_llm.py",
                "tests/test_harness_edit.py",
                "tests/test_kernel_auto_merge.py",
                "tests/test_lessons.py",
                "tests/test_migrate_project_parents.py",
                "tests/test_profiles.py",
                "tests/test_publish.py",
                "tests/test_repo_new.py",
                "tests/test_targets.py",
            ),
        )
        self.assertEqual(len(core258.allowed_paths or ()), 47)

        fahdocs14 = POLICIES["fah-docs-14"]
        self.assertFalse(fahdocs14.enabled)
        self.assertEqual(fahdocs14.repository, "free-autonomy-harness/fah-docs")
        self.assertEqual(fahdocs14.base_ref, "main")
        self.assertEqual(fahdocs14.head_ref, "docs/capabilities-sync-c1-c4")
        self.assertEqual(fahdocs14.pr, 14)
        self.assertEqual(fahdocs14.native_checks, ("test",))
        self.assertIsNone(fahdocs14.issue)
        self.assertIsNone(fahdocs14.issue_repo)
        self.assertEqual(
            fahdocs14.allowed_paths,
            ("guides/CAPABILITIES.md",),
        )
        self.assertEqual(len(fahdocs14.allowed_paths or ()), 1)

        fahdocs15 = POLICIES["fah-docs-15"]
        self.assertFalse(fahdocs15.enabled)
        self.assertEqual(fahdocs15.repository, "free-autonomy-harness/fah-docs")
        self.assertEqual(fahdocs15.base_ref, "main")
        self.assertEqual(fahdocs15.head_ref, "split2/c6-final")
        self.assertEqual(fahdocs15.pr, 15)
        self.assertEqual(fahdocs15.native_checks, ("test",))
        self.assertIsNone(fahdocs15.issue)
        self.assertIsNone(fahdocs15.issue_repo)
        self.assertEqual(
            fahdocs15.allowed_paths,
            ("runbooks/operator-runbook.md",),
        )
        self.assertEqual(len(fahdocs15.allowed_paths or ()), 1)

        fahverify10 = POLICIES["fah-verify-10"]
        self.assertFalse(fahverify10.enabled)
        self.assertEqual(fahverify10.repository, "free-autonomy-harness/fah-verify")
        self.assertEqual(fahverify10.base_ref, "main")
        self.assertEqual(fahverify10.head_ref, "fix/qualitative-gate-main")
        self.assertEqual(fahverify10.pr, 10)
        self.assertEqual(fahverify10.native_checks, ("test",))
        self.assertIsNone(fahverify10.issue)
        self.assertIsNone(fahverify10.issue_repo)
        self.assertEqual(
            fahverify10.allowed_paths,
            (
                ".github/workflows/meta-review.yml",
                "README.md",
                "docs/agent-guide.md",
                "scripts/meta_review.py",
                "tests/test_meta_review.py",
                "tests/test_meta_review_workflow.py",
            ),
        )
        self.assertEqual(len(fahverify10.allowed_paths or ()), 6)

        fahverify11 = POLICIES["fah-verify-11"]
        self.assertFalse(fahverify11.enabled)
        self.assertEqual(fahverify11.repository, "free-autonomy-harness/fah-verify")
        self.assertEqual(fahverify11.base_ref, "main")
        self.assertEqual(fahverify11.head_ref, "fix/verify-app-identity-main")
        self.assertEqual(fahverify11.pr, 11)
        self.assertEqual(fahverify11.native_checks, ("test",))
        self.assertIsNone(fahverify11.issue)
        self.assertIsNone(fahverify11.issue_repo)
        self.assertEqual(
            fahverify11.allowed_paths,
            (
                ".github/workflows/meta-review.yml",
                "README.md",
                "docs/agent-guide.md",
                "scripts/reviewer_app_identity.py",
                "tests/test_immunity.py",
                "tests/test_meta_review_workflow.py",
                "tests/test_reviewer_app_identity.py",
            ),
        )
        self.assertEqual(len(fahverify11.allowed_paths or ()), 7)

        harnesswork13 = POLICIES["harness-work-13"]
        self.assertFalse(harnesswork13.enabled)
        self.assertEqual(harnesswork13.repository, "free-autonomy-harness/fah-work")
        self.assertEqual(harnesswork13.base_ref, "main")
        self.assertEqual(harnesswork13.head_ref, "fix/test-user-ledger-parent-final")
        self.assertEqual(harnesswork13.pr, 13)
        self.assertEqual(harnesswork13.native_checks, ("test",))
        self.assertIsNone(harnesswork13.issue)
        self.assertIsNone(harnesswork13.issue_repo)
        self.assertEqual(
            harnesswork13.allowed_paths,
            (
                "scripts/test_user_requests.py",
                "tests/test_test_user.py",
                "tests/test_test_user_requests.py",
            ),
        )
        self.assertEqual(len(harnesswork13.allowed_paths or ()), 3)

        harnesswork14 = POLICIES["harness-work-14"]
        self.assertFalse(harnesswork14.enabled)
        self.assertEqual(harnesswork14.repository, "free-autonomy-harness/fah-work")
        self.assertEqual(harnesswork14.base_ref, "main")
        self.assertEqual(harnesswork14.head_ref, "fix/role-models-savant-muse")
        self.assertEqual(harnesswork14.pr, 14)
        self.assertEqual(harnesswork14.native_checks, ("test",))
        self.assertIsNone(harnesswork14.issue)
        self.assertIsNone(harnesswork14.issue_repo)
        self.assertEqual(
            harnesswork14.allowed_paths,
            (
                "scripts/prompt.en.md",
                "scripts/prompt.md",
                "scripts/subagent_protocol.py",
                "tests/test_subagent_roles.py",
            ),
        )
        self.assertEqual(len(harnesswork14.allowed_paths or ()), 4)

        harnesswork15 = POLICIES["harness-work-15"]
        self.assertFalse(harnesswork15.enabled)
        self.assertEqual(harnesswork15.repository, "free-autonomy-harness/fah-work")
        self.assertEqual(harnesswork15.base_ref, "main")
        self.assertEqual(harnesswork15.head_ref, "fix/retire-testuser-project-card")
        self.assertEqual(harnesswork15.pr, 15)
        self.assertEqual(harnesswork15.native_checks, ("test",))
        self.assertIsNone(harnesswork15.issue)
        self.assertIsNone(harnesswork15.issue_repo)
        self.assertEqual(
            harnesswork15.allowed_paths,
            (
                "scripts/test_user.py",
                "tests/test_project_card.py",
                "tests/test_test_user.py",
            ),
        )
        self.assertEqual(len(harnesswork15.allowed_paths or ()), 3)

        policy_self18 = POLICIES["fah-manage-settings-18"]
        self.assertFalse(policy_self18.enabled)
        self.assertEqual(
            policy_self18.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self18.base_ref, "main")
        self.assertEqual(policy_self18.head_ref, "chore/policy-batch2")
        self.assertEqual(policy_self18.pr, 18)
        self.assertEqual(policy_self18.native_checks, ("test",))
        self.assertIsNone(policy_self18.issue)
        self.assertIsNone(policy_self18.issue_repo)
        self.assertEqual(
            policy_self18.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        core259 = POLICIES["core-259"]
        self.assertFalse(core259.enabled)
        self.assertEqual(core259.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core259.base_ref, "main")
        self.assertEqual(core259.head_ref, "prep/core-ab-switch")
        self.assertEqual(core259.pr, 259)
        self.assertEqual(core259.native_checks, ("test",))
        self.assertIsNone(core259.issue)
        self.assertIsNone(core259.issue_repo)
        self.assertEqual(
            core259.allowed_paths,
            (
                ".github/workflows/ab-compare.yml",
                "tests/test_ab_compare_workflow.py",
            ),
        )
        self.assertEqual(len(core259.allowed_paths or ()), 2)

        core260 = POLICIES["core-260"]
        self.assertFalse(core260.enabled)
        self.assertEqual(core260.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core260.base_ref, "main")
        self.assertEqual(core260.head_ref, "prep/core-docs-switch2")
        self.assertEqual(core260.pr, 260)
        self.assertEqual(core260.native_checks, ("test",))
        self.assertIsNone(core260.issue)
        self.assertIsNone(core260.issue_repo)
        self.assertEqual(
            core260.allowed_paths,
            (
                ".github/workflows/ci.yml",
                "README.md",
                "docs/agent-guide.md",
                "tests/test_ci_workflow_docs.py",
            ),
        )
        self.assertEqual(len(core260.allowed_paths or ()), 4)

        core261 = POLICIES["core-261"]
        self.assertFalse(core261.enabled)
        self.assertEqual(core261.repository, "free-autonomy-harness/harness-core")
        self.assertEqual(core261.base_ref, "main")
        self.assertEqual(core261.head_ref, "prep/core-docs-deletion2")
        self.assertEqual(core261.pr, 261)
        self.assertEqual(core261.native_checks, ("test",))
        self.assertIsNone(core261.issue)
        self.assertIsNone(core261.issue_repo)
        self.assertEqual(
            core261.allowed_paths,
            (
                ".github/workflows/ci.yml",
                "README.md",
                "docs/CAPABILITIES.md",
                "docs/agent-guide.md",
                "docs/architecture.md",
                "docs/bootstrap.md",
                "docs/operations.md",
                "docs/operator-runbook.md",
                "docs/security.md",
                "docs/spec-flow.md",
                "scripts/check_docs.py",
                "tests/test_check_docs.py",
                "tests/test_ci_workflow_docs.py",
            ),
        )
        self.assertEqual(len(core261.allowed_paths or ()), 13)

        core262 = POLICIES["core-262"]
        self.assertFalse(core262.enabled)
        self.assertEqual(core262.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core262.base_ref, "main")
        self.assertEqual(core262.head_ref, "feat/target-register-combined")
        self.assertEqual(core262.pr, 262)
        self.assertEqual(core262.native_checks, ("test",))
        self.assertIsNone(core262.issue)
        self.assertIsNone(core262.issue_repo)
        self.assertEqual(
            core262.allowed_paths,
            (
                ".github/workflows/target-register.yml",
                "docs/operator-runbook.md",
                "scripts/common.py",
                "scripts/dispatch.py",
                "scripts/target_register.py",
                "tests/test_common.py",
                "tests/test_target_register.py",
                "tests/test_target_register_auto.py",
            ),
        )
        self.assertEqual(len(core262.allowed_paths or ()), 8)

        core263 = POLICIES["core-263"]
        self.assertFalse(core263.enabled)
        self.assertEqual(core263.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core263.base_ref, "main")
        self.assertEqual(core263.head_ref, "feat/project-card")
        self.assertEqual(core263.pr, 263)
        self.assertEqual(core263.native_checks, ("test",))
        self.assertIsNone(core263.issue)
        self.assertIsNone(core263.issue_repo)
        self.assertEqual(
            core263.allowed_paths,
            (
                ".github/workflows/daily.yml",
                "docs/operations.md",
                "scripts/project_report.py",
                "tests/test_project_card.py",
                "tests/test_project_report.py",
            ),
        )
        self.assertEqual(len(core263.allowed_paths or ()), 5)

        harnesswork16 = POLICIES["harness-work-16"]
        self.assertFalse(harnesswork16.enabled)
        self.assertEqual(harnesswork16.repository, "free-autonomy-harness/fah-work")
        self.assertEqual(harnesswork16.base_ref, "main")
        self.assertEqual(harnesswork16.head_ref, "fix/lessons-extract-repoint")
        self.assertEqual(harnesswork16.pr, 16)
        self.assertEqual(harnesswork16.native_checks, ("test",))
        self.assertIsNone(harnesswork16.issue)
        self.assertIsNone(harnesswork16.issue_repo)
        self.assertEqual(
            harnesswork16.allowed_paths,
            (
                ".github/workflows/lessons-extract.yml",
                "scripts/extract_lesson.py",
                "tests/test_extract_lesson.py",
                "tests/test_lessons_extract_workflow.py",
            ),
        )
        self.assertEqual(len(harnesswork16.allowed_paths or ()), 4)

        harnesswork17 = POLICIES["harness-work-17"]
        self.assertFalse(harnesswork17.enabled)
        self.assertEqual(harnesswork17.repository, "free-autonomy-harness/fah-work")
        self.assertEqual(harnesswork17.base_ref, "main")
        self.assertEqual(harnesswork17.head_ref, "feat/memory-mode-full")
        self.assertEqual(harnesswork17.pr, 17)
        self.assertEqual(harnesswork17.native_checks, ("test",))
        self.assertIsNone(harnesswork17.issue)
        self.assertIsNone(harnesswork17.issue_repo)
        self.assertEqual(
            harnesswork17.allowed_paths,
            (
                ".github/workflows/agent.yml",
                "scripts/fetch_issue.py",
                "tests/test_agent_memory_mode.py",
                "tests/test_fetch_issue.py",
                "tests/test_subagent.py",
            ),
        )
        self.assertEqual(len(harnesswork17.allowed_paths or ()), 5)

        fahshell13 = POLICIES["fah-shell-13"]
        self.assertFalse(fahshell13.enabled)
        self.assertEqual(fahshell13.repository, "free-autonomy-harness/fah-shell")
        self.assertEqual(fahshell13.base_ref, "main")
        self.assertEqual(fahshell13.head_ref, "feat/bench-m1-offline")
        self.assertEqual(fahshell13.pr, 13)
        self.assertEqual(fahshell13.native_checks, ("unit",))
        self.assertIsNone(fahshell13.issue)
        self.assertIsNone(fahshell13.issue_repo)
        self.assertEqual(
            fahshell13.allowed_paths,
            (
                ".github/workflows/harness2-lab.yml",
                "README.md",
                "scripts/harness2_lab.sh",
                "scripts/harness2_report.py",
                "tests/test_bench_m1.py",
                "tests/test_harness2_lab_workflow.py",
            ),
        )
        self.assertEqual(len(fahshell13.allowed_paths or ()), 6)

        console18 = POLICIES["harness-console-18"]
        self.assertFalse(console18.enabled)
        self.assertEqual(
            console18.repository, "free-autonomy-harness/fah-console"
        )
        self.assertEqual(console18.base_ref, "main")
        self.assertEqual(console18.head_ref, "fix/run-issue-recognition")
        self.assertEqual(console18.pr, 18)
        self.assertEqual(console18.native_checks, ("test",))
        self.assertIsNone(console18.issue)
        self.assertIsNone(console18.issue_repo)
        self.assertEqual(
            console18.allowed_paths,
            (
                "src/runs.test.ts",
                "src/runs.ts",
            ),
        )
        self.assertEqual(len(console18.allowed_paths or ()), 2)

        console19 = POLICIES["harness-console-19"]
        self.assertFalse(console19.enabled)
        self.assertEqual(
            console19.repository, "free-autonomy-harness/fah-console"
        )
        self.assertEqual(console19.base_ref, "main")
        self.assertEqual(console19.head_ref, "feat/console-ci")
        self.assertEqual(console19.pr, 19)
        self.assertEqual(console19.native_checks, ("test",))
        self.assertIsNone(console19.issue)
        self.assertIsNone(console19.issue_repo)
        self.assertEqual(console19.allowed_paths, (".github/workflows/ci.yml",))
        self.assertEqual(len(console19.allowed_paths or ()), 1)

        manage15 = POLICIES["fah-manage-settings-15"]
        self.assertFalse(manage15.enabled)
        self.assertEqual(
            manage15.repository, "free-autonomy-harness/fah-manage-settings"
        )
        self.assertEqual(manage15.base_ref, "main")
        self.assertEqual(manage15.head_ref, "fix/giveup-terminal-guards")
        self.assertEqual(manage15.pr, 15)
        self.assertEqual(manage15.native_checks, ("test",))
        self.assertIsNone(manage15.issue)
        self.assertIsNone(manage15.issue_repo)
        self.assertEqual(
            manage15.allowed_paths,
            (
                ".github/workflows/kernel-merge.yml",
                ".github/workflows/repo-new.yml",
                "scripts/kernel_merge.py",
                "scripts/repo_bootstrap.py",
                "tests/test_kernel_merge.py",
                "tests/test_repo_bootstrap.py",
            ),
        )
        self.assertEqual(len(manage15.allowed_paths or ()), 6)

        manage17 = POLICIES["fah-manage-settings-17"]
        self.assertFalse(manage17.enabled)
        self.assertEqual(
            manage17.repository, "free-autonomy-harness/fah-manage-settings"
        )
        self.assertEqual(manage17.base_ref, "main")
        self.assertEqual(manage17.head_ref, "docs/app-permissions-truth")
        self.assertEqual(manage17.pr, 17)
        self.assertEqual(manage17.native_checks, ("test",))
        self.assertIsNone(manage17.issue)
        self.assertIsNone(manage17.issue_repo)
        self.assertEqual(
            manage17.allowed_paths,
            (
                "README.md",
                "bootstrap/app-manifest.yml",
                "docs/agent-guide.md",
                "tests/test_app_permissions.py",
            ),
        )
        self.assertEqual(len(manage17.allowed_paths or ()), 4)

        policy_self20 = POLICIES["fah-manage-settings-20"]
        self.assertFalse(policy_self20.enabled)
        self.assertEqual(
            policy_self20.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self20.base_ref, "main")
        self.assertEqual(policy_self20.head_ref, "chore/policy-batch3")
        self.assertEqual(policy_self20.pr, 20)
        self.assertEqual(policy_self20.native_checks, ("test",))
        self.assertIsNone(policy_self20.issue)
        self.assertIsNone(policy_self20.issue_repo)
        self.assertEqual(
            policy_self20.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        policy_self21 = POLICIES["fah-manage-settings-21"]
        self.assertFalse(policy_self21.enabled)
        self.assertEqual(
            policy_self21.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self21.base_ref, "main")
        self.assertEqual(policy_self21.head_ref, "chore/policy-disable-stale")
        self.assertEqual(policy_self21.pr, 21)
        self.assertEqual(policy_self21.native_checks, ("test",))
        self.assertIsNone(policy_self21.issue)
        self.assertIsNone(policy_self21.issue_repo)
        self.assertEqual(
            policy_self21.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        manage23 = POLICIES["fah-manage-settings-23"]
        self.assertFalse(manage23.enabled)
        self.assertEqual(
            manage23.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(manage23.base_ref, "main")
        self.assertEqual(manage23.head_ref, "chore/rename-fah-refs")
        self.assertEqual(manage23.pr, 23)
        self.assertEqual(manage23.native_checks, ("test",))
        self.assertIsNone(manage23.issue)
        self.assertIsNone(manage23.issue_repo)
        self.assertEqual(
            manage23.allowed_paths,
            (
                ".github/workflows/app-permissions.yml",
                ".github/workflows/harness-edit-merge.yml",
                ".github/workflows/kernel-merge.yml",
                ".github/workflows/manual-dev-merge.yml",
                ".github/workflows/repo-new.yml",
                "README.md",
                "bootstrap/app-manifest.yml",
                "docs/agent-guide.md",
                "manual-dev-channels.yml",
                "scripts/harness_edit_merge.py",
                "scripts/kernel_merge.py",
                "scripts/manual_dev_merge.py",
                "scripts/repo_bootstrap.py",
                "settings.yml",
                "tests/test_harness_edit_merge.py",
                "tests/test_immunity.py",
                "tests/test_kernel_merge.py",
                "tests/test_manual_dev_merge.py",
                "tests/test_pages.py",
                "tests/test_repo_bootstrap.py",
                "tests/test_repository_names.py",
            ),
        )
        self.assertEqual(len(manage23.allowed_paths or ()), 21)

        policy_self24 = POLICIES["fah-manage-settings-24"]
        self.assertFalse(policy_self24.enabled)
        self.assertEqual(
            policy_self24.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self24.base_ref, "main")
        self.assertEqual(policy_self24.head_ref, "chore/policy-rename-manage23")
        self.assertEqual(policy_self24.pr, 24)
        self.assertEqual(policy_self24.native_checks, ("test",))
        self.assertIsNone(policy_self24.issue)
        self.assertIsNone(policy_self24.issue_repo)
        self.assertEqual(
            policy_self24.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        policy_self22 = POLICIES["fah-manage-settings-22"]
        self.assertFalse(policy_self22.enabled)
        self.assertEqual(
            policy_self22.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self22.base_ref, "main")
        self.assertEqual(policy_self22.head_ref, "chore/policy-core258-2paths")
        self.assertEqual(policy_self22.pr, 22)
        self.assertEqual(policy_self22.native_checks, ("test",))
        self.assertIsNone(policy_self22.issue)
        self.assertIsNone(policy_self22.issue_repo)
        self.assertEqual(
            policy_self22.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        fahdocs17 = POLICIES["fah-docs-17"]
        self.assertFalse(fahdocs17.enabled)
        self.assertEqual(fahdocs17.repository, "free-autonomy-harness/fah-docs")
        self.assertEqual(fahdocs17.base_ref, "main")
        self.assertEqual(fahdocs17.head_ref, "split2/c7-final")
        self.assertEqual(fahdocs17.pr, 17)
        self.assertEqual(fahdocs17.native_checks, ("docs",))
        self.assertIsNone(fahdocs17.issue)
        self.assertIsNone(fahdocs17.issue_repo)
        self.assertEqual(
            fahdocs17.allowed_paths,
            (
                ".github/workflows/ci.yml",
                ".github/workflows/test.yml",
                ".gitignore",
                "README.md",
                "scripts/check_docs.py",
                "tests/test_check_docs.py",
            ),
        )
        self.assertEqual(len(fahdocs17.allowed_paths or ()), 6)

        oauth4 = POLICIES["oauth-worker-tool-4"]
        self.assertFalse(oauth4.enabled)
        self.assertEqual(
            oauth4.repository, "free-autonomy-harness/dev-oauth"
        )
        self.assertEqual(oauth4.base_ref, "main")
        self.assertEqual(oauth4.head_ref, "chore/rename-fah-refs")
        self.assertEqual(oauth4.pr, 4)
        self.assertEqual(oauth4.native_checks, ("test",))
        self.assertIsNone(oauth4.issue)
        self.assertIsNone(oauth4.issue_repo)
        self.assertEqual(
            oauth4.allowed_paths,
            (
                "README.md",
                "test/worker.test.js",
            ),
        )
        self.assertEqual(len(oauth4.allowed_paths or ()), 2)

        fahshell17 = POLICIES["fah-shell-17"]
        self.assertFalse(fahshell17.enabled)
        self.assertEqual(fahshell17.repository, "free-autonomy-harness/fah-shell")
        self.assertEqual(fahshell17.base_ref, "main")
        self.assertEqual(fahshell17.head_ref, "chore/rename-fah-refs")
        self.assertEqual(fahshell17.pr, 17)
        self.assertEqual(fahshell17.native_checks, ("unit",))
        self.assertIsNone(fahshell17.issue)
        self.assertIsNone(fahshell17.issue_repo)
        self.assertEqual(
            fahshell17.allowed_paths,
            (
                ".github/workflows/memory-facts.yml",
                "README.md",
                "scripts/ab_support.py",
                "scripts/extract_lesson.py",
                "scripts/probe_budget.py",
                "scripts/shell_support.py",
                "tests/test_memory_workflow.py",
                "tests/test_probe_budget.py",
                "tests/test_publish_lessons.py",
            ),
        )
        self.assertEqual(len(fahshell17.allowed_paths or ()), 9)

        fahconnection6 = POLICIES["fah-connection-6"]
        self.assertFalse(fahconnection6.enabled)
        self.assertEqual(
            fahconnection6.repository, "free-autonomy-harness/fah-connection"
        )
        self.assertEqual(fahconnection6.base_ref, "main")
        self.assertEqual(fahconnection6.head_ref, "chore/rename-fah-refs")
        self.assertEqual(fahconnection6.pr, 6)
        self.assertEqual(fahconnection6.native_checks, ("test",))
        self.assertIsNone(fahconnection6.issue)
        self.assertIsNone(fahconnection6.issue_repo)
        self.assertEqual(
            fahconnection6.allowed_paths,
            ("README.md",),
        )
        self.assertEqual(len(fahconnection6.allowed_paths or ()), 1)

        fahwork23 = POLICIES["fah-work-23"]
        self.assertFalse(fahwork23.enabled)
        self.assertEqual(fahwork23.repository, "free-autonomy-harness/fah-work")
        self.assertEqual(fahwork23.base_ref, "main")
        self.assertEqual(fahwork23.head_ref, "chore/rename-fah-refs")
        self.assertEqual(fahwork23.pr, 23)
        self.assertEqual(fahwork23.native_checks, ("test",))
        self.assertIsNone(fahwork23.issue)
        self.assertIsNone(fahwork23.issue_repo)
        self.assertEqual(
            fahwork23.allowed_paths,
            (
                ".github/workflows/agent.yml",
                ".github/workflows/cost-report.yml",
                ".github/workflows/lessons-extract.yml",
                ".github/workflows/notify.yml",
                ".github/workflows/test-user.yml",
                "README.md",
                "docs/agent-guide.md",
                "scripts/attach_cost.py",
                "scripts/extract_lesson.py",
                "scripts/fetch_issue.py",
                "scripts/progress.py",
                "scripts/test_user.py",
            ),
        )
        self.assertEqual(len(fahwork23.allowed_paths or ()), 12)

        fahverify13 = POLICIES["fah-verify-13"]
        self.assertFalse(fahverify13.enabled)
        self.assertEqual(fahverify13.repository, "free-autonomy-harness/fah-verify")
        self.assertEqual(fahverify13.base_ref, "main")
        self.assertEqual(fahverify13.head_ref, "chore/rename-fah-refs")
        self.assertEqual(fahverify13.pr, 13)
        self.assertEqual(fahverify13.native_checks, ("test", "verify"))
        self.assertIsNone(fahverify13.issue)
        self.assertIsNone(fahverify13.issue_repo)
        self.assertEqual(
            fahverify13.allowed_paths,
            (
                ".github/workflows/meta-review.yml",
                ".github/workflows/verify.yml",
                "README.md",
                "docs/agent-guide.md",
                "review/kernel_review_prompt.md",
                "review/meta_review_prompt.md",
                "review/target_register_review_prompt.md",
                "tests/test_immunity.py",
                "tests/test_meta_review.py",
                "tests/test_meta_review_workflow.py",
                "tests/test_repository_names.py",
                "tests/test_verify_workflow.py",
            ),
        )
        self.assertEqual(len(fahverify13.allowed_paths or ()), 12)

        policy_self26 = POLICIES["fah-manage-settings-26"]
        self.assertFalse(policy_self26.enabled)
        self.assertEqual(
            policy_self26.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self26.base_ref, "main")
        self.assertEqual(policy_self26.head_ref, "chore/policy-batch4-channels")
        self.assertEqual(policy_self26.pr, 26)
        self.assertEqual(policy_self26.native_checks, ("test",))
        self.assertIsNone(policy_self26.issue)
        self.assertIsNone(policy_self26.issue_repo)
        self.assertEqual(
            policy_self26.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        fahconsole21 = POLICIES["fah-console-21"]
        self.assertFalse(fahconsole21.enabled)
        self.assertEqual(
            fahconsole21.repository, "free-autonomy-harness/fah-console"
        )
        self.assertEqual(fahconsole21.base_ref, "main")
        self.assertEqual(fahconsole21.head_ref, "fix/auth-scopes-and-flow")
        self.assertEqual(fahconsole21.pr, 21)
        self.assertEqual(fahconsole21.native_checks, ("test",))
        self.assertIsNone(fahconsole21.issue)
        self.assertIsNone(fahconsole21.issue_repo)
        self.assertEqual(
            fahconsole21.allowed_paths,
            (
                ".github/workflows/deploy.yml",
                "README.md",
                "app.browser.e2e.ts",
                "index.html",
                "oauth_exchange_server.py",
                "package-lock.json",
                "package.json",
                "playwright.config.ts",
                "src/App.tsx",
                "src/auth/appConfig.ts",
                "src/auth/loginFlow.test.ts",
                "src/auth/loginFlow.ts",
                "src/auth/oauth.test.ts",
                "src/auth/oauth.ts",
                "src/auth/session.ts",
                "src/auth/storage.test.ts",
                "src/auth/storage.ts",
                "src/auth/types.ts",
                "src/auth/webFlow.test.ts",
                "src/auth/webFlow.ts",
                "src/chronicle/chronicle.ts",
                "src/components/ConsolePage.tsx",
                "src/components/CreateRepoStatus.tsx",
                "src/components/CreateRepositoryForm.tsx",
                "src/components/DeviceCodePage.tsx",
                "src/components/KeyVaultPanel.tsx",
                "src/components/LoginPage.tsx",
                "src/config.test.ts",
                "src/config.ts",
                "src/createRepoStatus.test.ts",
                "src/createRepoStatus.ts",
                "src/dashboard.test.ts",
                "src/dashboard.ts",
                "src/eventBus.test.ts",
                "src/eventBus.ts",
                "src/githubDashboard.test.ts",
                "src/githubDashboard.ts",
                "src/keyVault.test.ts",
                "src/keyVault.ts",
                "src/permissions.test.ts",
                "src/permissions.ts",
                "src/repositoryTasks.test.ts",
                "src/repositoryTasks.ts",
                "src/runbook.test.ts",
                "src/runbookMarks.ts",
                "src/runs.test.ts",
                "src/runs.ts",
            ),
        )
        self.assertEqual(len(fahconsole21.allowed_paths or ()), 47)

        coredocs277 = POLICIES["core-docs-277"]
        self.assertFalse(coredocs277.enabled)
        self.assertEqual(coredocs277.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(coredocs277.base_ref, "main")
        self.assertEqual(coredocs277.head_ref, "docs/rename-fah-console")
        self.assertEqual(coredocs277.pr, 277)
        self.assertEqual(coredocs277.native_checks, ("test",))
        self.assertIsNone(coredocs277.issue)
        self.assertIsNone(coredocs277.issue_repo)
        self.assertEqual(
            coredocs277.allowed_paths,
            (
                "docs/bootstrap.md",
                "docs/operator-runbook.md",
            ),
        )
        self.assertEqual(len(coredocs277.allowed_paths or ()), 2)

        manage25 = POLICIES["fah-manage-settings-25"]
        self.assertFalse(manage25.enabled)
        self.assertEqual(
            manage25.repository, "free-autonomy-harness/fah-manage-settings"
        )
        self.assertEqual(manage25.base_ref, "main")
        self.assertEqual(manage25.head_ref, "fix/app-workflows-permission")
        self.assertEqual(manage25.pr, 25)
        self.assertEqual(manage25.native_checks, ("test",))
        self.assertIsNone(manage25.issue)
        self.assertIsNone(manage25.issue_repo)
        self.assertEqual(
            manage25.allowed_paths,
            (
                "bootstrap/app-manifest.yml",
                "tests/test_app_permissions.py",
            ),
        )
        self.assertEqual(len(manage25.allowed_paths or ()), 2)

        manage27 = POLICIES["fah-manage-settings-27"]
        self.assertFalse(manage27.enabled)
        self.assertEqual(
            manage27.repository, "free-autonomy-harness/fah-manage-settings"
        )
        self.assertEqual(manage27.base_ref, "main")
        self.assertEqual(manage27.head_ref, "fix/connection-token-scope")
        self.assertEqual(manage27.pr, 27)
        self.assertEqual(manage27.native_checks, ("test",))
        self.assertIsNone(manage27.issue)
        self.assertIsNone(manage27.issue_repo)
        self.assertEqual(
            manage27.allowed_paths,
            (
                ".github/workflows/manual-dev-merge.yml",
                "tests/test_manual_dev_merge.py",
                "tests/test_repository_names.py",
            ),
        )
        self.assertEqual(len(manage27.allowed_paths or ()), 3)

        fahwork24egress = POLICIES["fah-work-24-egress"]
        self.assertFalse(fahwork24egress.enabled)
        self.assertEqual(fahwork24egress.repository, "free-autonomy-harness/fah-work")
        self.assertEqual(fahwork24egress.base_ref, "main")
        self.assertEqual(fahwork24egress.head_ref, "test/freellmapi-egress")
        self.assertEqual(fahwork24egress.pr, 24)
        self.assertEqual(fahwork24egress.native_checks, ("test",))
        self.assertIsNone(fahwork24egress.issue)
        self.assertIsNone(fahwork24egress.issue_repo)
        self.assertEqual(
            fahwork24egress.allowed_paths,
            (
                "scripts/egress-allowlist.sh",
                "tests/test_freellmapi.py",
            ),
        )
        self.assertEqual(len(fahwork24egress.allowed_paths or ()), 2)

        fahdocs19 = POLICIES["fah-docs-19"]
        self.assertFalse(fahdocs19.enabled)
        self.assertEqual(fahdocs19.repository, "free-autonomy-harness/fah-docs")
        self.assertEqual(fahdocs19.base_ref, "main")
        self.assertEqual(fahdocs19.head_ref, "chore/rename-fah-refs")
        self.assertEqual(fahdocs19.pr, 19)
        self.assertEqual(fahdocs19.native_checks, ("docs",))
        self.assertIsNone(fahdocs19.issue)
        self.assertIsNone(fahdocs19.issue_repo)
        self.assertEqual(
            fahdocs19.allowed_paths,
            (
                "README.md",
                "guides/agent-guide-core.md",
                "guides/agent-guide-manage-settings.md",
                "guides/agent-guide-verify.md",
                "guides/agent-guide-work.md",
                "runbooks/operator-runbook.md",
            ),
        )
        self.assertEqual(len(fahdocs19.allowed_paths or ()), 6)

        policy_self28 = POLICIES["fah-manage-settings-28"]
        self.assertFalse(policy_self28.enabled)
        self.assertEqual(
            policy_self28.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self28.base_ref, "main")
        self.assertEqual(policy_self28.head_ref, "chore/policy-batch5-channels")
        self.assertEqual(policy_self28.pr, 28)
        self.assertEqual(policy_self28.native_checks, ("test",))
        self.assertIsNone(policy_self28.issue)
        self.assertIsNone(policy_self28.issue_repo)
        self.assertEqual(
            policy_self28.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        coredaily278 = POLICIES["core-daily-278"]
        self.assertFalse(coredaily278.enabled)
        self.assertEqual(
            coredaily278.repository, "free-autonomy-harness/fah-core"
        )
        self.assertEqual(coredaily278.base_ref, "main")
        self.assertEqual(coredaily278.head_ref, "fix/daily-work-repo-resolve")
        self.assertEqual(coredaily278.pr, 278)
        self.assertEqual(coredaily278.native_checks, ("test",))
        self.assertIsNone(coredaily278.issue)
        self.assertIsNone(coredaily278.issue_repo)
        self.assertEqual(
            coredaily278.allowed_paths,
            (
                ".github/workflows/daily.yml",
                "tests/test_ab_batch_token.py",
                "tests/test_ab_batch_workflow.py",
                "tests/test_daily.py",
            ),
        )
        self.assertEqual(len(coredaily278.allowed_paths or ()), 4)

        core_268 = POLICIES["core-268"]
        self.assertFalse(core_268.enabled)
        self.assertEqual(core_268.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core_268.base_ref, "main")
        self.assertEqual(core_268.head_ref, "fix/deploy-gate-hardening")
        self.assertEqual(core_268.pr, 268)
        self.assertEqual(core_268.native_checks, ("test",))
        self.assertIsNone(core_268.issue)
        self.assertIsNone(core_268.issue_repo)
        self.assertEqual(
            core_268.allowed_paths,
            (
                "docs/architecture.md",
                "publish/deploy.py",
                "publish/run.py",
                "tests/test_deploy.py",
                "tests/test_publish_deploy_gate.py",
            ),
        )
        self.assertEqual(len(core_268.allowed_paths or ()), 5)

        corec5280 = POLICIES["core-c5-280"]
        self.assertFalse(corec5280.enabled)
        self.assertEqual(corec5280.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(corec5280.base_ref, "main")
        self.assertEqual(corec5280.head_ref, "prep/core-ab-report-removal")
        self.assertEqual(corec5280.pr, 280)
        self.assertEqual(corec5280.native_checks, ("test",))
        self.assertIsNone(corec5280.issue)
        self.assertIsNone(corec5280.issue_repo)
        self.assertEqual(
            corec5280.allowed_paths,
            (
                "docs/architecture.md",
                "docs/operator-runbook.md",
                "scripts/ab_report.py",
                "scripts/probe_budget.py",
                "tests/test_ab_report.py",
                "tests/test_probe_budget.py",
            ),
        )
        self.assertEqual(len(corec5280.allowed_paths or ()), 6)

        corec3279 = POLICIES["core-c3-279"]
        self.assertFalse(corec3279.enabled)
        self.assertEqual(corec3279.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(corec3279.base_ref, "main")
        self.assertEqual(corec3279.head_ref, "prep/core-harness2-switch-final")
        self.assertEqual(corec3279.pr, 279)
        self.assertEqual(corec3279.native_checks, ("test",))
        self.assertIsNone(corec3279.issue)
        self.assertIsNone(corec3279.issue_repo)
        self.assertEqual(
            corec3279.allowed_paths,
            (
                ".github/workflows/harness2-lab.yml",
                "scripts/harness2_lab.sh",
                "scripts/harness2_report.py",
                "tests/test_harness2_lab_workflow.py",
                "tests/test_harness2_report.py",
            ),
        )
        self.assertEqual(len(corec3279.allowed_paths or ()), 5)

        fahshell15 = POLICIES["fah-shell-15"]
        self.assertFalse(fahshell15.enabled)
        self.assertEqual(
            fahshell15.repository, "free-autonomy-harness/fah-shell"
        )
        self.assertEqual(fahshell15.base_ref, "main")
        self.assertEqual(fahshell15.head_ref, "feat/memory-publish-main")
        self.assertEqual(fahshell15.pr, 15)
        self.assertEqual(fahshell15.native_checks, ("unit",))
        self.assertIsNone(fahshell15.issue)
        self.assertIsNone(fahshell15.issue_repo)
        self.assertEqual(
            fahshell15.allowed_paths,
            (
                ".github/workflows/memory-publish.yml",
                "README.md",
                "memory/draft.json",
                "scripts/publish_lessons.py",
                "tests/test_memory_publish_workflow.py",
                "tests/test_publish_lessons.py",
            ),
        )
        self.assertEqual(len(fahshell15.allowed_paths or ()), 6)

        policy_self29 = POLICIES["fah-manage-settings-29"]
        self.assertFalse(policy_self29.enabled)
        self.assertEqual(
            policy_self29.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self29.base_ref, "main")
        self.assertEqual(policy_self29.head_ref, "chore/policy-batch6-channels")
        self.assertEqual(policy_self29.pr, 29)
        self.assertEqual(policy_self29.native_checks, ("test",))
        self.assertIsNone(policy_self29.issue)
        self.assertIsNone(policy_self29.issue_repo)
        self.assertEqual(
            policy_self29.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        core274 = POLICIES["core-274"]
        self.assertFalse(core274.enabled)
        self.assertEqual(core274.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core274.base_ref, "main")
        self.assertEqual(core274.head_ref, "fix/repo-new-target-review")
        self.assertEqual(core274.pr, 274)
        self.assertEqual(core274.native_checks, ("test",))
        self.assertIsNone(core274.issue)
        self.assertIsNone(core274.issue_repo)
        self.assertEqual(
            core274.allowed_paths,
            (
                ".github/workflows/target-register.yml",
                "docs/operator-runbook.md",
                "scripts/common.py",
                "scripts/dispatch.py",
                "scripts/repo_new.py",
                "scripts/target_register.py",
                "tests/test_common.py",
                "tests/test_dispatch_triage.py",
                "tests/test_repo_new.py",
                "tests/test_target_register.py",
                "tests/test_target_register_auto.py",
            ),
        )
        self.assertEqual(len(core274.allowed_paths or ()), 11)

        core276 = POLICIES["core-276"]
        self.assertFalse(core276.enabled)
        self.assertEqual(core276.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core276.base_ref, "main")
        self.assertEqual(core276.head_ref, "fix/dispatch-extra-review")
        self.assertEqual(core276.pr, 276)
        self.assertEqual(core276.native_checks, ("test",))
        self.assertIsNone(core276.issue)
        self.assertIsNone(core276.issue_repo)
        self.assertEqual(
            core276.allowed_paths,
            (
                ".github/workflows/target-register.yml",
                "scripts/common.py",
                "scripts/dispatch.py",
                "tests/test_comment_pagination.py",
                "tests/test_dispatch_comment_rescue.py",
                "tests/test_dispatch_extra_review.py",
                "tests/test_dispatch_subissues.py",
                "tests/test_dispatch_triage.py",
                "tests/test_flow.py",
                "tests/test_target_register.py",
            ),
        )
        self.assertEqual(len(core276.allowed_paths or ()), 10)

        policy_self30 = POLICIES["fah-manage-settings-30"]
        self.assertFalse(policy_self30.enabled)
        self.assertEqual(
            policy_self30.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self30.base_ref, "main")
        self.assertEqual(policy_self30.head_ref, "chore/policy-batch7-channels")
        self.assertEqual(policy_self30.pr, 30)
        self.assertEqual(policy_self30.native_checks, ("test",))
        self.assertIsNone(policy_self30.issue)
        self.assertIsNone(policy_self30.issue_repo)
        self.assertEqual(
            policy_self30.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        console22 = POLICIES["fah-console-22"]
        self.assertFalse(console22.enabled)
        self.assertEqual(console22.repository, "free-autonomy-harness/fah-console")
        self.assertEqual(console22.base_ref, "main")
        self.assertEqual(console22.head_ref, "feat/console-ux-p65")
        self.assertEqual(console22.pr, 22)
        self.assertEqual(console22.native_checks, ("test",))
        self.assertIsNone(console22.issue)
        self.assertIsNone(console22.issue_repo)
        self.assertEqual(
            console22.allowed_paths,
            (
                "README.md",
                "app.browser.e2e.ts",
                "src/components/ConsolePage.tsx",
                "src/components/StartNavigation.tsx",
                "src/components/TestUserResults.tsx",
                "src/config.ts",
                "src/consoleNav.ts",
                "src/consoleUx.test.tsx",
                "src/styles.css",
                "src/testUser.test.ts",
                "src/testUser.ts",
            ),
        )
        self.assertEqual(len(console22.allowed_paths or ()), 11)

        shell18 = POLICIES["fah-shell-18"]
        self.assertFalse(shell18.enabled)
        self.assertEqual(shell18.repository, "free-autonomy-harness/fah-shell")
        self.assertEqual(shell18.base_ref, "main")
        self.assertEqual(shell18.head_ref, "feat/memory-draft-migrate")
        self.assertEqual(shell18.pr, 18)
        self.assertEqual(shell18.native_checks, ("unit",))
        self.assertIsNone(shell18.issue)
        self.assertIsNone(shell18.issue_repo)
        self.assertEqual(
            shell18.allowed_paths,
            (
                "README.md",
                "memory/draft.json",
                "tests/test_memory_publish_workflow.py",
            ),
        )
        self.assertEqual(len(shell18.allowed_paths or ()), 3)

        work25 = POLICIES["fah-work-25-w1"]
        self.assertFalse(work25.enabled)
        self.assertEqual(work25.repository, "free-autonomy-harness/fah-work")
        self.assertEqual(work25.base_ref, "main")
        self.assertEqual(work25.head_ref, "fix/lessons-extract-no-publish")
        self.assertEqual(work25.pr, 25)
        self.assertEqual(work25.native_checks, ("test",))
        self.assertIsNone(work25.issue)
        self.assertIsNone(work25.issue_repo)
        self.assertEqual(
            work25.allowed_paths,
            (
                ".github/workflows/lessons-extract.yml",
                "scripts/extract_lesson.py",
                "tests/test_lessons_extract_workflow.py",
            ),
        )
        self.assertEqual(len(work25.allowed_paths or ()), 3)

        work26 = POLICIES["fah-work-26-testuser"]
        self.assertFalse(work26.enabled)
        self.assertEqual(work26.repository, "free-autonomy-harness/fah-work")
        self.assertEqual(work26.base_ref, "main")
        self.assertEqual(work26.head_ref, "test/testuser-ledger-regression")
        self.assertEqual(work26.pr, 26)
        self.assertEqual(work26.native_checks, ("test",))
        self.assertIsNone(work26.issue)
        self.assertIsNone(work26.issue_repo)
        self.assertEqual(
            work26.allowed_paths,
            (
                "tests/test_extract_lesson.py",
                "tests/test_notify_integrations.py",
                "tests/test_test_user_requests.py",
            ),
        )
        self.assertEqual(len(work26.allowed_paths or ()), 3)

        policy_self31 = POLICIES["fah-manage-settings-31"]
        self.assertFalse(policy_self31.enabled)
        self.assertEqual(
            policy_self31.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self31.base_ref, "main")
        self.assertEqual(policy_self31.head_ref, "chore/policy-batch8-channels")
        self.assertEqual(policy_self31.pr, 31)
        self.assertEqual(policy_self31.native_checks, ("test",))
        self.assertIsNone(policy_self31.issue)
        self.assertIsNone(policy_self31.issue_repo)
        self.assertEqual(
            policy_self31.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        core281 = POLICIES["core-281"]
        self.assertFalse(core281.enabled)
        self.assertEqual(core281.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core281.base_ref, "main")
        self.assertEqual(core281.head_ref, "prep/core-docs-switch-final")
        self.assertEqual(core281.pr, 281)
        self.assertEqual(core281.native_checks, ("test",))
        self.assertIsNone(core281.issue)
        self.assertIsNone(core281.issue_repo)
        self.assertEqual(
            core281.allowed_paths,
            (
                ".github/workflows/ci.yml",
                "README.md",
                "docs/agent-guide.md",
                "tests/test_ci_workflow_docs.py",
            ),
        )
        self.assertEqual(len(core281.allowed_paths or ()), 4)

        core282 = POLICIES["core-282"]
        # Disabled by channel cleanup: PR #282 closed without merge 2026-12-20;
        # channel kept as audit record.
        self.assertFalse(core282.enabled)
        self.assertEqual(core282.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core282.base_ref, "main")
        self.assertEqual(core282.head_ref, "prep/core-docs-removal-final")
        self.assertEqual(core282.pr, 282)
        self.assertEqual(core282.native_checks, ("test",))
        self.assertIsNone(core282.issue)
        self.assertIsNone(core282.issue_repo)
        self.assertEqual(
            core282.allowed_paths,
            (
                ".github/workflows/ci.yml",
                "README.md",
                "docs/CAPABILITIES.md",
                "docs/agent-guide.md",
                "docs/architecture.md",
                "docs/bootstrap.md",
                "docs/operations.md",
                "docs/security.md",
                "docs/spec-flow.md",
                "scripts/check_docs.py",
                "tests/test_check_docs.py",
                "tests/test_ci_workflow_docs.py",
            ),
        )
        self.assertEqual(len(core282.allowed_paths or ()), 12)

        verify14 = POLICIES["fah-verify-14"]
        self.assertFalse(verify14.enabled)
        self.assertEqual(verify14.repository, "free-autonomy-harness/fah-verify")
        self.assertEqual(verify14.base_ref, "main")
        self.assertEqual(verify14.head_ref, "fix/meta-review-5xx-retry")
        self.assertEqual(verify14.pr, 14)
        self.assertEqual(verify14.native_checks, ("test", "verify"))
        self.assertIsNone(verify14.issue)
        self.assertIsNone(verify14.issue_repo)
        self.assertEqual(
            verify14.allowed_paths,
            (
                "scripts/meta_review.py",
                "tests/test_meta_review.py",
            ),
        )
        self.assertEqual(len(verify14.allowed_paths or ()), 2)

        policy_self32 = POLICIES["fah-manage-settings-32"]
        self.assertFalse(policy_self32.enabled)
        self.assertEqual(
            policy_self32.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self32.base_ref, "main")
        self.assertEqual(policy_self32.head_ref, "chore/policy-batch9-channels")
        self.assertEqual(policy_self32.pr, 32)
        self.assertEqual(policy_self32.native_checks, ("test",))
        self.assertIsNone(policy_self32.issue)
        self.assertIsNone(policy_self32.issue_repo)
        self.assertEqual(
            policy_self32.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        verify15 = POLICIES["fah-verify-15"]
        self.assertFalse(verify15.enabled)
        self.assertEqual(verify15.repository, "free-autonomy-harness/fah-verify")
        self.assertEqual(verify15.base_ref, "main")
        self.assertEqual(verify15.head_ref, "fix/meta-review-diff-limit")
        self.assertEqual(verify15.pr, 15)
        self.assertEqual(verify15.native_checks, ("test", "verify"))
        self.assertIsNone(verify15.issue)
        self.assertIsNone(verify15.issue_repo)
        self.assertEqual(
            verify15.allowed_paths,
            (
                "README.md",
                "docs/agent-guide.md",
                "scripts/meta_review.py",
                "tests/test_meta_review.py",
            ),
        )
        self.assertEqual(len(verify15.allowed_paths or ()), 4)

        policy_self35 = POLICIES["fah-manage-settings-35"]
        self.assertFalse(policy_self35.enabled)
        self.assertEqual(
            policy_self35.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self35.base_ref, "main")
        self.assertEqual(policy_self35.head_ref, "chore/policy-verify15-channel")
        self.assertEqual(policy_self35.pr, 35)
        self.assertEqual(policy_self35.native_checks, ("test",))
        self.assertIsNone(policy_self35.issue)
        self.assertIsNone(policy_self35.issue_repo)
        self.assertEqual(
            policy_self35.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        core285 = POLICIES["core-285"]
        self.assertFalse(core285.enabled)
        self.assertEqual(core285.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core285.base_ref, "main")
        self.assertEqual(core285.head_ref, "fix/stale-active-reconcile")
        self.assertEqual(core285.pr, 285)
        self.assertEqual(core285.native_checks, ("test",))
        self.assertIsNone(core285.issue)
        self.assertIsNone(core285.issue_repo)
        self.assertEqual(
            core285.allowed_paths,
            (
                ".github/workflows/health.yml",
                "scripts/reconcile_active.py",
                "tests/test_reconcile_active.py",
            ),
        )
        self.assertEqual(len(core285.allowed_paths or ()), 3)

        work29 = POLICIES["fah-work-29"]
        self.assertFalse(work29.enabled)
        self.assertEqual(work29.repository, "free-autonomy-harness/fah-work")
        self.assertEqual(work29.base_ref, "main")
        self.assertEqual(work29.head_ref, "fix/testuser-request-dedup")
        self.assertEqual(work29.pr, 29)
        self.assertEqual(work29.native_checks, ("test",))
        self.assertIsNone(work29.issue)
        self.assertIsNone(work29.issue_repo)
        self.assertEqual(
            work29.allowed_paths,
            (
                "docs/agent-guide.md",
                "scripts/test_user.py",
                "scripts/test_user_requests.py",
                "tests/test_test_user.py",
                "tests/test_test_user_requests.py",
            ),
        )
        self.assertEqual(len(work29.allowed_paths or ()), 5)

        console23 = POLICIES["fah-console-23"]
        self.assertFalse(console23.enabled)
        self.assertEqual(console23.repository, "free-autonomy-harness/fah-console")
        self.assertEqual(console23.base_ref, "main")
        self.assertEqual(console23.head_ref, "fix/runbook-secrets-repo")
        self.assertEqual(console23.pr, 23)
        self.assertEqual(console23.native_checks, ("test",))
        self.assertIsNone(console23.issue)
        self.assertIsNone(console23.issue_repo)
        self.assertEqual(
            console23.allowed_paths,
            (
                "app.browser.e2e.ts",
                "src/components/RunbookChecklist.tsx",
                "src/runbook.test.ts",
                "src/runbook.ts",
            ),
        )
        self.assertEqual(len(console23.allowed_paths or ()), 4)

        oauth5 = POLICIES["oauth-worker-tool-5"]
        self.assertFalse(oauth5.enabled)
        self.assertEqual(oauth5.repository, "free-autonomy-harness/dev-oauth")
        self.assertEqual(oauth5.base_ref, "main")
        self.assertEqual(oauth5.head_ref, "fix/allowed-origin-production")
        self.assertEqual(oauth5.pr, 5)
        self.assertEqual(oauth5.native_checks, ("test",))
        self.assertIsNone(oauth5.issue)
        self.assertIsNone(oauth5.issue_repo)
        self.assertEqual(
            oauth5.allowed_paths,
            (
                "README.md",
                "test/config.test.js",
                "wrangler.toml",
            ),
        )
        self.assertEqual(len(oauth5.allowed_paths or ()), 3)

        policy_self36 = POLICIES["fah-manage-settings-36"]
        self.assertFalse(policy_self36.enabled)
        self.assertEqual(
            policy_self36.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self36.base_ref, "main")
        self.assertEqual(policy_self36.head_ref, "chore/policy-consolidated-channels")
        self.assertEqual(policy_self36.pr, 36)
        self.assertEqual(policy_self36.native_checks, ("test",))
        self.assertIsNone(policy_self36.issue)
        self.assertIsNone(policy_self36.issue_repo)
        self.assertEqual(
            policy_self36.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        oauth6 = POLICIES["oauth-worker-tool-6"]
        self.assertFalse(oauth6.enabled)
        self.assertEqual(oauth6.repository, "free-autonomy-harness/dev-oauth")
        self.assertEqual(oauth6.base_ref, "main")
        self.assertEqual(oauth6.head_ref, "fix/exchange-input-hardening")
        self.assertEqual(oauth6.pr, 6)
        self.assertEqual(oauth6.native_checks, ("test",))
        self.assertIsNone(oauth6.issue)
        self.assertIsNone(oauth6.issue_repo)
        self.assertEqual(
            oauth6.allowed_paths,
            (
                "README.md",
                "test/worker.test.js",
                "worker.js",
            ),
        )
        self.assertEqual(len(oauth6.allowed_paths or ()), 3)

        core284 = POLICIES["core-capabilities-284"]
        self.assertFalse(core284.enabled)
        self.assertEqual(core284.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core284.base_ref, "main")
        self.assertEqual(core284.head_ref, "docs/capabilities-audit-2026-12-15")
        self.assertEqual(core284.pr, 284)
        self.assertEqual(core284.native_checks, ("test",))
        self.assertIsNone(core284.issue)
        self.assertIsNone(core284.issue_repo)
        self.assertEqual(core284.allowed_paths, ("docs/CAPABILITIES.md",))
        self.assertEqual(len(core284.allowed_paths or ()), 1)

        work30 = POLICIES["fah-work-30"]
        self.assertFalse(work30.enabled)
        self.assertEqual(work30.repository, "free-autonomy-harness/fah-work")
        self.assertEqual(work30.base_ref, "main")
        self.assertEqual(work30.head_ref, "fix/subagent-monitor-freellmapi")
        self.assertEqual(work30.pr, 30)
        self.assertEqual(work30.native_checks, ("test",))
        self.assertIsNone(work30.issue)
        self.assertIsNone(work30.issue_repo)
        self.assertEqual(
            work30.allowed_paths,
            (
                "README.md",
                "docs/agent-guide.md",
                "scripts/run_agent.sh",
                "scripts/subagent_monitor.py",
                "scripts/subagent_once.py",
                "tests/test_coding_subagent.py",
                "tests/test_freellmapi.py",
                "tests/test_subagent.py",
            ),
        )
        self.assertEqual(len(work30.allowed_paths or ()), 8)

        policy_self39 = POLICIES["fah-manage-settings-39"]
        self.assertFalse(policy_self39.enabled)
        self.assertEqual(
            policy_self39.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self39.base_ref, "main")
        self.assertEqual(
            policy_self39.head_ref, "chore/policy-consolidated-channels-3"
        )
        self.assertEqual(policy_self39.pr, 39)
        self.assertEqual(policy_self39.native_checks, ("test",))
        self.assertIsNone(policy_self39.issue)
        self.assertIsNone(policy_self39.issue_repo)
        self.assertEqual(
            policy_self39.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        fahdocs16 = POLICIES["fah-docs-16"]
        self.assertFalse(fahdocs16.enabled)
        self.assertEqual(fahdocs16.repository, "free-autonomy-harness/fah-docs")
        self.assertEqual(fahdocs16.base_ref, "main")
        self.assertEqual(fahdocs16.head_ref, "docs/freellmapi-runbook")
        self.assertEqual(fahdocs16.pr, 16)
        self.assertEqual(fahdocs16.native_checks, ("docs",))
        self.assertIsNone(fahdocs16.issue)
        self.assertIsNone(fahdocs16.issue_repo)
        self.assertEqual(
            fahdocs16.allowed_paths,
            ("guides/freellmapi-runbook.md",),
        )
        self.assertEqual(len(fahdocs16.allowed_paths or ()), 1)

        fahdocs18 = POLICIES["fah-docs-18"]
        self.assertFalse(fahdocs18.enabled)
        self.assertEqual(fahdocs18.repository, "free-autonomy-harness/fah-docs")
        self.assertEqual(fahdocs18.base_ref, "main")
        self.assertEqual(fahdocs18.head_ref, "docs/module-author-guide")
        self.assertEqual(fahdocs18.pr, 18)
        self.assertEqual(fahdocs18.native_checks, ("docs",))
        self.assertIsNone(fahdocs18.issue)
        self.assertIsNone(fahdocs18.issue_repo)
        self.assertEqual(
            fahdocs18.allowed_paths,
            ("guides/module-author-guide.md",),
        )
        self.assertEqual(len(fahdocs18.allowed_paths or ()), 1)

        policy_self40 = POLICIES["fah-manage-settings-40"]
        self.assertFalse(policy_self40.enabled)
        self.assertEqual(
            policy_self40.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self40.base_ref, "main")
        self.assertEqual(
            policy_self40.head_ref, "chore/policy-consolidated-channels-4"
        )
        self.assertEqual(policy_self40.pr, 40)
        self.assertEqual(policy_self40.native_checks, ("test",))
        self.assertIsNone(policy_self40.issue)
        self.assertIsNone(policy_self40.issue_repo)
        self.assertEqual(
            policy_self40.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        fahdocs20 = POLICIES["fah-docs-20"]
        self.assertFalse(fahdocs20.enabled)
        self.assertEqual(fahdocs20.repository, "free-autonomy-harness/fah-docs")
        self.assertEqual(fahdocs20.base_ref, "main")
        self.assertEqual(fahdocs20.head_ref, "docs/runbook-section8-port")
        self.assertEqual(fahdocs20.pr, 20)
        self.assertEqual(fahdocs20.native_checks, ("docs",))
        self.assertIsNone(fahdocs20.issue)
        self.assertIsNone(fahdocs20.issue_repo)
        self.assertEqual(
            fahdocs20.allowed_paths,
            ("runbooks/operator-runbook.md",),
        )
        self.assertEqual(len(fahdocs20.allowed_paths or ()), 1)

        policy_self33 = POLICIES["fah-manage-settings-33"]
        self.assertFalse(policy_self33.enabled)
        self.assertEqual(
            policy_self33.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self33.base_ref, "main")
        self.assertEqual(policy_self33.head_ref, "chore/policy-batch10-channels")
        self.assertEqual(policy_self33.pr, 33)
        self.assertEqual(policy_self33.native_checks, ("test",))
        self.assertIsNone(policy_self33.issue)
        self.assertIsNone(policy_self33.issue_repo)
        self.assertEqual(
            policy_self33.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        shell_ab_c6 = POLICIES["fah-shell-ab-compare-c6"]
        self.assertFalse(shell_ab_c6.enabled)
        self.assertEqual(shell_ab_c6.repository, "free-autonomy-harness/fah-shell")
        self.assertEqual(shell_ab_c6.base_ref, "main")
        self.assertEqual(shell_ab_c6.head_ref, "feat/ab-compare-c6")
        self.assertEqual(shell_ab_c6.pr, 19)
        self.assertEqual(shell_ab_c6.native_checks, ("unit",))
        self.assertIsNone(shell_ab_c6.issue)
        self.assertIsNone(shell_ab_c6.issue_repo)
        self.assertEqual(
            shell_ab_c6.allowed_paths,
            (
                "README.md",
                "scripts/ab_compare.py",
                "tests/test_ab_compare.py",
            ),
        )
        self.assertEqual(len(shell_ab_c6.allowed_paths or ()), 3)

        core283 = POLICIES["core-283"]
        self.assertFalse(core283.enabled)
        self.assertEqual(core283.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core283.base_ref, "main")
        self.assertEqual(core283.head_ref, "prep/core-lessons-removal-final")
        self.assertEqual(core283.pr, 283)
        self.assertEqual(core283.native_checks, ("test",))
        self.assertIsNone(core283.issue)
        self.assertIsNone(core283.issue_repo)
        self.assertEqual(
            core283.allowed_paths,
            (
                ".github/workflows/lessons.yml",
                "memory/draft.json",
                "scripts/harness_edit.py",
                "scripts/publish_lessons.py",
                "tests/test_lessons.py",
            ),
        )
        self.assertEqual(len(core283.allowed_paths or ()), 5)

        policy_self34 = POLICIES["fah-manage-settings-34"]
        self.assertFalse(policy_self34.enabled)
        self.assertEqual(
            policy_self34.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self34.base_ref, "main")
        self.assertEqual(policy_self34.head_ref, "chore/policy-batch11-channels")
        self.assertEqual(policy_self34.pr, 34)
        self.assertEqual(policy_self34.native_checks, ("test",))
        self.assertIsNone(policy_self34.issue)
        self.assertIsNone(policy_self34.issue_repo)
        self.assertEqual(
            policy_self34.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        console25 = POLICIES["fah-console-25"]
        self.assertFalse(console25.enabled)
        self.assertEqual(console25.repository, "free-autonomy-harness/fah-console")
        self.assertEqual(console25.base_ref, "main")
        self.assertEqual(
            console25.head_ref, "fix/console-p1-auth-chronicle-eventbus"
        )
        self.assertEqual(console25.pr, 25)
        self.assertEqual(console25.native_checks, ("test",))
        self.assertIsNone(console25.issue)
        self.assertIsNone(console25.issue_repo)
        self.assertEqual(
            console25.allowed_paths,
            (
                "src/auth/oauth.test.ts",
                "src/auth/oauth.ts",
                "src/auth/session.test.ts",
                "src/auth/session.ts",
                "src/auth/webFlow.test.ts",
                "src/auth/webFlow.ts",
                "src/chronicle/chronicle.test.ts",
                "src/chronicle/chronicle.ts",
                "src/chronicle/useChronicle.ts",
                "src/eventBus.test.ts",
                "src/eventBus.ts",
            ),
        )
        self.assertEqual(len(console25.allowed_paths or ()), 11)

        console24 = POLICIES["fah-console-24"]
        self.assertFalse(console24.enabled)
        self.assertEqual(console24.repository, "free-autonomy-harness/fah-console")
        self.assertEqual(console24.base_ref, "main")
        self.assertEqual(console24.head_ref, "fix/keyvault-org-secrets")
        self.assertEqual(console24.pr, 24)
        self.assertEqual(console24.native_checks, ("test",))
        self.assertIsNone(console24.issue)
        self.assertIsNone(console24.issue_repo)
        self.assertEqual(
            console24.allowed_paths,
            (
                "src/components/KeyVaultPanel.tsx",
                "src/keyVault.test.ts",
                "src/keyVault.ts",
                "src/styles.css",
            ),
        )
        self.assertEqual(len(console24.allowed_paths or ()), 4)

        console27 = POLICIES["fah-console-27"]
        self.assertFalse(console27.enabled)
        self.assertEqual(console27.repository, "free-autonomy-harness/fah-console")
        self.assertEqual(console27.base_ref, "main")
        self.assertEqual(
            console27.head_ref, "fix/console20-p2-create-repo-dashboard"
        )
        self.assertEqual(console27.pr, 27)
        self.assertEqual(console27.native_checks, ("test",))
        self.assertIsNone(console27.issue)
        self.assertIsNone(console27.issue_repo)
        self.assertEqual(
            console27.allowed_paths,
            (
                "src/components/CreateRepoStatus.tsx",
                "src/components/CreateRepositoryForm.tsx",
                "src/config.test.ts",
                "src/config.ts",
                "src/createRepoStatus.test.ts",
                "src/createRepoStatus.ts",
                "src/dashboard.test.ts",
                "src/dashboard.ts",
                "src/repositoryTasks.test.ts",
                "src/repositoryTasks.ts",
            ),
        )
        self.assertEqual(len(console27.allowed_paths or ()), 10)

        console26 = POLICIES["fah-console-26"]
        self.assertFalse(console26.enabled)
        self.assertEqual(console26.repository, "free-autonomy-harness/fah-console")
        self.assertEqual(console26.base_ref, "main")
        self.assertEqual(console26.head_ref, "fix/keyvault-org-followup")
        self.assertEqual(console26.pr, 26)
        self.assertEqual(console26.native_checks, ("test",))
        self.assertIsNone(console26.issue)
        self.assertIsNone(console26.issue_repo)
        self.assertEqual(
            console26.allowed_paths,
            (
                "src/components/KeyVaultPanel.tsx",
                "src/keyVault.test.ts",
                "src/keyVault.ts",
            ),
        )
        self.assertEqual(len(console26.allowed_paths or ()), 3)

        work31 = POLICIES["fah-work-31"]
        self.assertFalse(work31.enabled)
        self.assertEqual(work31.repository, "free-autonomy-harness/fah-work")
        self.assertEqual(work31.base_ref, "main")
        self.assertEqual(work31.head_ref, "fix/route-idle-activity")
        self.assertEqual(work31.pr, 31)
        self.assertEqual(work31.native_checks, ("test",))
        self.assertIsNone(work31.issue)
        self.assertIsNone(work31.issue_repo)
        self.assertEqual(
            work31.allowed_paths,
            (
                "README.md",
                "docs/agent-guide.md",
                "scripts/run_chain.py",
                "tests/test_chain.py",
            ),
        )
        self.assertEqual(len(work31.allowed_paths or ()), 4)

        work28 = POLICIES["fah-work-28"]
        # Disabled by channel cleanup: PR #28 merged 2026-12-20;
        # channel kept as audit record.
        self.assertFalse(work28.enabled)
        self.assertEqual(work28.repository, "free-autonomy-harness/fah-work")
        self.assertEqual(work28.base_ref, "main")
        self.assertEqual(work28.head_ref, "feat/freellmapi-runner-step")
        self.assertEqual(work28.pr, 28)
        self.assertEqual(work28.native_checks, ("test",))
        self.assertIsNone(work28.issue)
        self.assertIsNone(work28.issue_repo)
        self.assertEqual(
            work28.allowed_paths,
            (
                ".github/workflows/agent.yml",
                "tests/test_freellmapi.py",
            ),
        )
        self.assertEqual(len(work28.allowed_paths or ()), 2)

        work19 = POLICIES["fah-work-19"]
        self.assertFalse(work19.enabled)
        self.assertEqual(work19.repository, "free-autonomy-harness/fah-work")
        self.assertEqual(work19.base_ref, "main")
        self.assertEqual(work19.head_ref, "fix/testuser-critical")
        self.assertEqual(work19.pr, 19)
        self.assertEqual(work19.native_checks, ("test",))
        self.assertIsNone(work19.issue)
        self.assertIsNone(work19.issue_repo)
        self.assertEqual(
            work19.allowed_paths,
            (
                ".github/workflows/test-user.yml",
                "scripts/test_user.py",
                "tests/test_test_user.py",
                "tests/test_test_user_workflow.py",
            ),
        )
        self.assertEqual(len(work19.allowed_paths or ()), 4)

        manage41 = POLICIES["fah-manage-settings-41"]
        self.assertFalse(manage41.enabled)
        self.assertEqual(
            manage41.repository, "free-autonomy-harness/fah-manage-settings"
        )
        self.assertEqual(manage41.base_ref, "main")
        self.assertEqual(manage41.head_ref, "feat/harness-reconcile")
        self.assertEqual(manage41.pr, 41)
        self.assertEqual(manage41.native_checks, ("test",))
        self.assertIsNone(manage41.issue)
        self.assertIsNone(manage41.issue_repo)
        self.assertEqual(
            manage41.allowed_paths,
            (
                "scripts/reconcile.py",
                "tests/test_reconcile.py",
            ),
        )
        self.assertEqual(len(manage41.allowed_paths or ()), 2)

        core290 = POLICIES["core-290"]
        self.assertFalse(core290.enabled)
        self.assertEqual(core290.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core290.base_ref, "main")
        self.assertEqual(core290.head_ref, "fix/publish-merge-update-branch")
        self.assertEqual(core290.pr, 290)
        self.assertEqual(core290.native_checks, ("test",))
        self.assertIsNone(core290.issue)
        self.assertIsNone(core290.issue_repo)
        self.assertEqual(
            core290.allowed_paths,
            (
                "docs/operator-runbook.md",
                "publish/merge.py",
                "publish/pr.py",
                "publish/revert.py",
                "publish/run.py",
                "tests/test_merge_robust.py",
                "tests/test_update_branch.py",
            ),
        )
        self.assertEqual(len(core290.allowed_paths or ()), 7)

        oauth7 = POLICIES["oauth-worker-tool-7"]
        # Disabled by channel cleanup: PR #7 merged 2026-12-20;
        # channel kept as audit record.
        self.assertFalse(oauth7.enabled)
        self.assertEqual(oauth7.repository, "free-autonomy-harness/dev-oauth")
        self.assertEqual(oauth7.base_ref, "main")
        self.assertEqual(oauth7.head_ref, "feat/exchange-rate-limit")
        self.assertEqual(oauth7.pr, 7)
        self.assertEqual(oauth7.native_checks, ("test",))
        self.assertIsNone(oauth7.issue)
        self.assertIsNone(oauth7.issue_repo)
        self.assertEqual(
            oauth7.allowed_paths,
            (
                "README.md",
                "test/config.test.js",
                "test/worker.test.js",
                "worker.js",
                "wrangler.toml",
            ),
        )
        self.assertEqual(len(oauth7.allowed_paths or ()), 5)

        policy_self43 = POLICIES["fah-manage-settings-43"]
        self.assertFalse(policy_self43.enabled)
        self.assertEqual(
            policy_self43.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self43.base_ref, "main")
        self.assertEqual(policy_self43.head_ref, "chore/policy-batch13-channels")
        self.assertEqual(policy_self43.pr, 43)
        self.assertEqual(policy_self43.native_checks, ("test",))
        self.assertIsNone(policy_self43.issue)
        self.assertIsNone(policy_self43.issue_repo)
        self.assertEqual(
            policy_self43.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )
        policy_self42 = POLICIES["fah-manage-settings-42"]
        self.assertFalse(policy_self42.enabled)
        self.assertEqual(
            policy_self42.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self42.base_ref, "main")
        self.assertEqual(
            policy_self42.head_ref, "chore/policy-cleanup-disable-merged"
        )
        self.assertEqual(policy_self42.pr, 42)
        self.assertEqual(policy_self42.native_checks, ("test",))
        self.assertIsNone(policy_self42.issue)
        self.assertIsNone(policy_self42.issue_repo)
        self.assertEqual(
            policy_self42.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )
        self.assertEqual(len(policy_self42.allowed_paths or ()), 2)

        connection_3 = POLICIES["fah-connection-3"]
        self.assertFalse(connection_3.enabled)
        self.assertEqual(connection_3.repository, "free-autonomy-harness/fah-connection")
        self.assertEqual(connection_3.base_ref, "main")
        self.assertEqual(connection_3.head_ref, "feat/hello-export-e2e")
        self.assertEqual(connection_3.pr, 3)
        self.assertEqual(connection_3.native_checks, ("test",))
        self.assertIsNone(connection_3.issue)
        self.assertIsNone(connection_3.issue_repo)
        self.assertEqual(
            connection_3.allowed_paths,
            (
                "README.md",
                "connectors/telegram/module.yml",
                "connectors/telegram/send.py",
                "connectors/telegram/test_send.py",
                "fah_connection/bus.py",
                "fah_connection/console.py",
                "fah_connection/errors.py",
                "fah_connection/event_store.py",
                "fah_connection/executor.py",
                "fah_connection/manifest.py",
                "fah_connection/modules.py",
                "module.yml",
                "modules.json",
                "modules/hello-export/hello_export/__init__.py",
                "modules/hello-export/hello_export/events.py",
                "modules/hello-export/module.yml",
                "requirements.txt",
                "tests/support.py",
                "tests/test_bus.py",
                "tests/test_console_view.py",
                "tests/test_event_store.py",
                "tests/test_hello_export.py",
                "tests/test_manifest.py",
                "tests/test_modules.py",
                "tests/test_registry.py",
                "tests/test_repository_dispatch.py",
            ),
        )
        self.assertEqual(len(connection_3.allowed_paths or ()), 26)

        docs_22 = POLICIES["fah-docs-22"]
        self.assertFalse(docs_22.enabled)
        self.assertEqual(docs_22.repository, "free-autonomy-harness/fah-docs")
        self.assertEqual(docs_22.base_ref, "main")
        self.assertEqual(docs_22.head_ref, "docs/rename-notes-cutover")
        self.assertEqual(docs_22.pr, 22)
        self.assertEqual(docs_22.native_checks, ("docs",))
        self.assertIsNone(docs_22.issue)
        self.assertIsNone(docs_22.issue_repo)
        self.assertEqual(
            docs_22.allowed_paths,
            (
                "guides/bootstrap.md",
                "runbooks/operator-runbook.md",
            ),
        )
        self.assertEqual(len(docs_22.allowed_paths or ()), 2)

        shell_21 = POLICIES["fah-shell-21"]
        self.assertFalse(shell_21.enabled)
        self.assertEqual(shell_21.repository, "free-autonomy-harness/fah-shell")
        self.assertEqual(shell_21.base_ref, "main")
        self.assertEqual(shell_21.head_ref, "feat/ab-benchmark-skeleton")
        self.assertEqual(shell_21.pr, 21)
        self.assertEqual(shell_21.native_checks, ("unit",))
        self.assertIsNone(shell_21.issue)
        self.assertIsNone(shell_21.issue_repo)
        self.assertEqual(
            shell_21.allowed_paths,
            (
                "README.md",
                "benchmarks/ab_fixture_results.example.json",
                "benchmarks/ab_subset.json",
                "scripts/ab_benchmark.py",
                "scripts/harness2_lab.sh",
                "scripts/harness2_report.py",
                "tests/test_ab_benchmark.py",
                "tests/test_bench_m1.py",
            ),
        )
        self.assertEqual(len(shell_21.allowed_paths or ()), 8)

        console_31 = POLICIES["fah-console-31"]
        self.assertFalse(console_31.enabled)
        self.assertEqual(console_31.repository, "free-autonomy-harness/fah-console")
        self.assertEqual(console_31.base_ref, "main")
        self.assertEqual(console_31.head_ref, "fix/console20-p3-runs-permissions")
        self.assertEqual(console_31.pr, 31)
        self.assertEqual(console_31.native_checks, ("test",))
        self.assertIsNone(console_31.issue)
        self.assertIsNone(console_31.issue_repo)
        self.assertEqual(
            console_31.allowed_paths,
            (
                "src/components/RunsSection.tsx",
                "src/runs.test.ts",
                "src/runs.ts",
                "src/styles.css",
            ),
        )
        self.assertEqual(len(console_31.allowed_paths or ()), 4)

        work_32 = POLICIES["fah-work-32"]
        self.assertFalse(work_32.enabled)
        self.assertEqual(work_32.repository, "free-autonomy-harness/fah-work")
        self.assertEqual(work_32.base_ref, "main")
        self.assertEqual(work_32.head_ref, "feat/testuser-v3-slice-a")
        self.assertEqual(work_32.pr, 32)
        self.assertEqual(work_32.native_checks, ("test",))
        self.assertIsNone(work_32.issue)
        self.assertIsNone(work_32.issue_repo)
        self.assertEqual(
            work_32.allowed_paths,
            (
                "docs/agent-guide.md",
                "scripts/test_user.py",
                "scripts/test_user_requests.py",
                "tests/test_test_user.py",
                "tests/test_test_user_requests.py",
            ),
        )
        self.assertEqual(len(work_32.allowed_paths or ()), 5)

        work_34 = POLICIES["fah-work-34"]
        self.assertFalse(work_34.enabled)
        self.assertEqual(work_34.repository, "free-autonomy-harness/fah-work")
        self.assertEqual(work_34.base_ref, "main")
        self.assertEqual(work_34.head_ref, "feat/testuser-b")
        self.assertEqual(work_34.pr, 34)
        self.assertEqual(work_34.native_checks, ("test",))
        self.assertIsNone(work_34.issue)
        self.assertIsNone(work_34.issue_repo)
        self.assertEqual(
            work_34.allowed_paths,
            (
                "config/test-user-rename-pairs.yml",
                "scripts/test_user.py",
                "tests/test_test_user.py",
            ),
        )
        self.assertEqual(len(work_34.allowed_paths or ()), 3)

        policy_self52 = POLICIES["fah-manage-settings-52"]
        self.assertFalse(policy_self52.enabled)
        self.assertEqual(
            policy_self52.repository, "free-autonomy-harness/fah-manage-settings"
        )
        self.assertEqual(policy_self52.base_ref, "main")
        self.assertEqual(policy_self52.head_ref, "chore/policy-fah-work-34")
        self.assertEqual(policy_self52.pr, 52)
        self.assertEqual(policy_self52.native_checks, ("test",))
        self.assertIsNone(policy_self52.issue)
        self.assertIsNone(policy_self52.issue_repo)
        self.assertEqual(
            policy_self52.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )
        self.assertEqual(len(policy_self52.allowed_paths or ()), 2)

        manage_settings_44 = POLICIES["fah-manage-settings-44"]
        self.assertFalse(manage_settings_44.enabled)
        self.assertEqual(manage_settings_44.repository, "free-autonomy-harness/fah-manage-settings")
        self.assertEqual(manage_settings_44.base_ref, "main")
        self.assertEqual(manage_settings_44.head_ref, "feat/harness-reconcile-workflow")
        self.assertEqual(manage_settings_44.pr, 44)
        self.assertEqual(manage_settings_44.native_checks, ("test",))
        self.assertIsNone(manage_settings_44.issue)
        self.assertIsNone(manage_settings_44.issue_repo)
        self.assertEqual(
            manage_settings_44.allowed_paths,
            (
                ".github/workflows/manage.yml",
                "README.md",
                "docs/agent-guide.md",
                "tests/test_reconcile_workflow.py",
            ),
        )
        self.assertEqual(len(manage_settings_44.allowed_paths or ()), 4)

        policy_self45 = POLICIES["fah-manage-settings-45"]
        self.assertFalse(policy_self45.enabled)
        self.assertEqual(
            policy_self45.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self45.base_ref, "main")
        self.assertEqual(policy_self45.head_ref, "chore/policy-batch14-channels")
        self.assertEqual(policy_self45.pr, 45)
        self.assertEqual(policy_self45.native_checks, ("test",))
        self.assertIsNone(policy_self45.issue)
        self.assertIsNone(policy_self45.issue_repo)
        self.assertEqual(
            policy_self45.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        core_266 = POLICIES["core-266"]
        self.assertFalse(core_266.enabled)
        self.assertEqual(core_266.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core_266.base_ref, "main")
        self.assertEqual(core_266.head_ref, "feat/premerge-gate-core")
        self.assertEqual(core_266.pr, 266)
        self.assertEqual(core_266.native_checks, ("test",))
        self.assertIsNone(core_266.issue)
        self.assertIsNone(core_266.issue_repo)
        self.assertEqual(
            core_266.allowed_paths,
            (
                ".github/workflows/chronicle.yml",
                ".github/workflows/publish.yml",
                ".github/workflows/scaffold.yml",
                "deploy/scaffold.py",
                "publish/deploy.py",
                "publish/pr.py",
                "publish/revert.py",
                "publish/run.py",
                "scripts/chronicle.py",
                "scripts/common.py",
                "scripts/premerge_gate.py",
                "targets/core.yml",
                "tests/test_chronicle.py",
                "tests/test_common.py",
                "tests/test_flow.py",
                "tests/test_guard.py",
                "tests/test_merge_robust.py",
                "tests/test_premerge_gate.py",
                "tests/test_publish.py",
                "tests/test_scaffold.py",
                "tests/test_update_branch.py",
            ),
        )
        self.assertEqual(len(core_266.allowed_paths or ()), 21)

        core_298 = POLICIES["core-298"]
        # P8 cleanup: superseded by core-298-a/b/c stack (fah-core-316/317/318).
        self.assertFalse(core_298.enabled)
        self.assertEqual(core_298.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core_298.base_ref, "main")
        self.assertEqual(core_298.head_ref, "slice200-giveup")
        self.assertEqual(core_298.pr, 298)
        self.assertEqual(core_298.native_checks, ("test",))
        self.assertIsNone(core_298.issue)
        self.assertIsNone(core_298.issue_repo)
        self.assertEqual(
            core_298.allowed_paths,
            (
                ".github/workflows/give-up.yml",
                ".github/workflows/publish.yml",
                "publish/run.py",
                "scripts/bootstrap_labels.py",
                "scripts/common.py",
                "scripts/dispatch.py",
                "scripts/give_up.py",
                "scripts/issues_cleanup.py",
                "scripts/notify.py",
                "scripts/progress_check.py",
                "scripts/resume.py",
                "tests/test_common.py",
                "tests/test_dispatch_comment_rescue.py",
                "tests/test_dispatch_dry_run.py",
                "tests/test_dispatch_slots.py",
                "tests/test_dispatch_triage.py",
                "tests/test_flow.py",
                "tests/test_freellmapi_llm.py",
                "tests/test_give_up_workflow.py",
                "tests/test_idle_watchdog.py",
                "tests/test_issues_cleanup.py",
                "tests/test_kernel_auto_merge.py",
                "tests/test_merge_robust.py",
                "tests/test_merge_summary.py",
                "tests/test_progress_check.py",
                "tests/test_publish.py",
                "tests/test_publish_stagnation.py",
                "tests/test_resume_publish.py",
                "tests/test_safe_exit.py",
                "tests/test_target_register.py",
            ),
        )
        self.assertEqual(len(core_298.allowed_paths or ()), 30)

        console_32 = POLICIES["fah-console-32"]
        self.assertFalse(console_32.enabled)
        self.assertEqual(console_32.repository, "free-autonomy-harness/fah-console")
        self.assertEqual(console_32.base_ref, "main")
        self.assertEqual(console_32.head_ref, "fix/console20-p4-dashboard-hardening")
        self.assertEqual(console_32.pr, 32)
        self.assertEqual(console_32.native_checks, ("test",))
        self.assertIsNone(console_32.issue)
        self.assertIsNone(console_32.issue_repo)
        self.assertEqual(
            console_32.allowed_paths,
            (
                "src/App.tsx",
                "src/components/ConsolePage.tsx",
                "src/dashboardView.test.ts",
                "src/dashboardView.ts",
                "src/githubDashboard.test.ts",
                "src/githubDashboard.ts",
            ),
        )
        self.assertEqual(len(console_32.allowed_paths or ()), 6)

        console_33 = POLICIES["fah-console-33"]
        self.assertFalse(console_33.enabled)
        self.assertEqual(console_33.repository, "free-autonomy-harness/fah-console")
        self.assertEqual(console_33.base_ref, "main")
        self.assertEqual(console_33.head_ref, "feat/console-guest-mode")
        self.assertEqual(console_33.pr, 33)
        self.assertEqual(console_33.native_checks, ("test",))
        self.assertIsNone(console_33.issue)
        self.assertIsNone(console_33.issue_repo)
        self.assertEqual(
            console_33.allowed_paths,
            (
                "README.md",
                "app.browser.e2e.ts",
                "src/App.tsx",
                "src/access.ts",
                "src/components/ConsolePage.tsx",
                "src/components/CreateRepositoryForm.tsx",
                "src/components/DashboardProjects.tsx",
                "src/components/DeviceCodePage.tsx",
                "src/components/LoginPage.tsx",
                "src/components/OAuthCallbackPage.tsx",
                "src/components/RunsSection.tsx",
                "src/components/StartNavigation.tsx",
                "src/components/TestUserResults.tsx",
                "src/consoleNav.ts",
                "src/consoleUx.test.tsx",
                "src/githubDashboard.ts",
                "src/guestMode.test.tsx",
                "src/repositoryTasks.ts",
                "src/runs.ts",
                "src/styles.css",
                "src/testUser.ts",
            ),
        )
        self.assertEqual(len(console_33.allowed_paths or ()), 21)

        policy_self56 = POLICIES["fah-manage-settings-56"]
        self.assertFalse(policy_self56.enabled)
        self.assertEqual(
            policy_self56.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self56.base_ref, "main")
        self.assertEqual(policy_self56.head_ref, "chore/policy-console-33")
        self.assertEqual(policy_self56.pr, 56)
        self.assertEqual(policy_self56.native_checks, ("test",))
        self.assertIsNone(policy_self56.issue)
        self.assertIsNone(policy_self56.issue_repo)
        self.assertEqual(
            policy_self56.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        policy_self46 = POLICIES["fah-manage-settings-46"]
        self.assertFalse(policy_self46.enabled)
        self.assertEqual(
            policy_self46.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self46.base_ref, "main")
        self.assertEqual(policy_self46.head_ref, "chore/policy-batch15-channels")
        self.assertEqual(policy_self46.pr, 46)
        self.assertEqual(policy_self46.native_checks, ("test",))
        self.assertIsNone(policy_self46.issue)
        self.assertIsNone(policy_self46.issue_repo)
        self.assertEqual(
            policy_self46.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        policy_self47 = POLICIES["fah-manage-settings-47"]
        self.assertFalse(policy_self47.enabled)
        self.assertEqual(
            policy_self47.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self47.base_ref, "main")
        self.assertEqual(policy_self47.head_ref, "chore/policy-batch16-channels")
        self.assertEqual(policy_self47.pr, 47)
        self.assertEqual(policy_self47.native_checks, ("test",))
        self.assertIsNone(policy_self47.issue)
        self.assertIsNone(policy_self47.issue_repo)
        self.assertEqual(
            policy_self47.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        shell_parity = POLICIES["fah-shell-parity-docstring"]
        self.assertFalse(shell_parity.enabled)
        self.assertEqual(shell_parity.repository, "free-autonomy-harness/fah-shell")
        self.assertEqual(shell_parity.base_ref, "main")
        self.assertEqual(shell_parity.head_ref, "fix/structured-memory-docstring-fah")
        self.assertEqual(shell_parity.pr, 20)
        self.assertEqual(shell_parity.native_checks, ("unit",))
        self.assertIsNone(shell_parity.issue)
        self.assertIsNone(shell_parity.issue_repo)
        self.assertEqual(
            shell_parity.allowed_paths,
            ("scripts/structured_memory.py",),
        )
        self.assertEqual(len(shell_parity.allowed_paths or ()), 1)

        work_parity = POLICIES["fah-work-parity-sync"]
        self.assertFalse(work_parity.enabled)
        self.assertEqual(work_parity.repository, "free-autonomy-harness/fah-work")
        self.assertEqual(work_parity.base_ref, "main")
        self.assertEqual(work_parity.head_ref, "sync/structured-memory-parity")
        self.assertEqual(work_parity.pr, 27)
        self.assertEqual(work_parity.native_checks, ("test",))
        self.assertIsNone(work_parity.issue)
        self.assertIsNone(work_parity.issue_repo)
        self.assertEqual(
            work_parity.allowed_paths,
            (
                "scripts/structured_memory.py",
                "tests/test_structured_memory_parity.py",
            ),
        )
        self.assertEqual(len(work_parity.allowed_paths or ()), 2)

        policy_self48 = POLICIES["fah-manage-settings-48"]
        self.assertFalse(policy_self48.enabled)
        self.assertEqual(
            policy_self48.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self48.base_ref, "main")
        self.assertEqual(policy_self48.head_ref, "chore/policy-batch17-parity")
        self.assertEqual(policy_self48.pr, 48)
        self.assertEqual(policy_self48.native_checks, ("test",))
        self.assertIsNone(policy_self48.issue)
        self.assertIsNone(policy_self48.issue_repo)
        self.assertEqual(
            policy_self48.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        docs_23 = POLICIES["fah-docs-23"]
        self.assertFalse(docs_23.enabled)
        self.assertEqual(docs_23.repository, "free-autonomy-harness/fah-docs")
        self.assertEqual(docs_23.base_ref, "main")
        self.assertEqual(docs_23.head_ref, "docs/port-core-post-cutover-deltas")
        self.assertEqual(docs_23.pr, 23)
        self.assertEqual(docs_23.native_checks, ("docs",))
        self.assertIsNone(docs_23.issue)
        self.assertIsNone(docs_23.issue_repo)
        self.assertEqual(
            docs_23.allowed_paths,
            (
                "architecture/architecture.md",
                "runbooks/operator-runbook.md",
            ),
        )
        self.assertEqual(len(docs_23.allowed_paths or ()), 2)

        docs_24 = POLICIES["fah-docs-24"]
        self.assertFalse(docs_24.enabled)
        self.assertEqual(docs_24.repository, "free-autonomy-harness/fah-docs")
        self.assertEqual(docs_24.base_ref, "main")
        self.assertEqual(docs_24.head_ref, "docs/preserve-contracts-before-core-deletion")
        self.assertEqual(docs_24.pr, 24)
        self.assertEqual(docs_24.native_checks, ("docs",))
        self.assertIsNone(docs_24.issue)
        self.assertIsNone(docs_24.issue_repo)
        self.assertEqual(
            docs_24.allowed_paths,
            (
                "architecture/architecture.md",
                "guides/agent-guide-core.md",
            ),
        )
        self.assertEqual(len(docs_24.allowed_paths or ()), 2)

        work_35 = POLICIES["fah-work-35"]
        self.assertFalse(work_35.enabled)
        self.assertEqual(work_35.repository, "free-autonomy-harness/fah-work")
        self.assertEqual(work_35.base_ref, "main")
        self.assertEqual(work_35.head_ref, "feat/testuser-c")
        self.assertEqual(work_35.pr, 35)
        self.assertEqual(work_35.native_checks, ("test",))
        self.assertIsNone(work_35.issue)
        self.assertIsNone(work_35.issue_repo)
        self.assertEqual(
            work_35.allowed_paths,
            (
                "scripts/test_user.py",
                "scripts/test_user_requests.py",
                "tests/test_test_user.py",
                "tests/test_test_user_requests.py",
            ),
        )
        self.assertEqual(len(work_35.allowed_paths or ()), 4)

        core_302 = POLICIES["core-302"]
        # PR #302 merged; P9 cleanup keeps it as an audit record.
        self.assertFalse(core_302.enabled)
        self.assertEqual(core_302.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core_302.base_ref, "main")
        self.assertEqual(core_302.head_ref, "feat/ab-quality-core")
        self.assertEqual(core_302.pr, 302)
        self.assertEqual(core_302.native_checks, ("test",))
        self.assertIsNone(core_302.issue)
        self.assertIsNone(core_302.issue_repo)
        self.assertEqual(
            core_302.allowed_paths,
            (
                "scripts/ab_batch.py",
                "scripts/ab_quality.py",
                "tests/test_ab_batch.py",
                "tests/test_ab_quality.py",
            ),
        )
        self.assertEqual(len(core_302.allowed_paths or ()), 4)

        core_307 = POLICIES["core-307"]
        self.assertFalse(core_307.enabled)
        self.assertEqual(core_307.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core_307.base_ref, "main")
        self.assertEqual(core_307.head_ref, "test/premerge-gate-integration-followup")
        self.assertEqual(core_307.pr, 307)
        self.assertEqual(core_307.native_checks, ("test",))
        self.assertIsNone(core_307.issue)
        self.assertIsNone(core_307.issue_repo)
        self.assertEqual(
            core_307.allowed_paths,
            (
                "tests/test_premerge_direct_review.py",
                "tests/test_premerge_hardening_integration.py",
            ),
        )
        self.assertEqual(len(core_307.allowed_paths or ()), 2)

        verify_16 = POLICIES["fah-verify-16"]
        self.assertFalse(verify_16.enabled)
        self.assertEqual(verify_16.repository, "free-autonomy-harness/fah-verify")
        self.assertEqual(verify_16.base_ref, "main")
        self.assertEqual(verify_16.head_ref, "fix/meta-review-sse-stream")
        self.assertEqual(verify_16.pr, 16)
        self.assertEqual(verify_16.native_checks, ("test", "verify"))
        self.assertIsNone(verify_16.issue)
        self.assertIsNone(verify_16.issue_repo)
        self.assertEqual(
            verify_16.allowed_paths,
            ("scripts/meta_review.py", "tests/test_meta_review.py"),
        )
        self.assertEqual(len(verify_16.allowed_paths or ()), 2)

        verify_18 = POLICIES["fah-verify-18"]
        self.assertFalse(verify_18.enabled)
        self.assertEqual(verify_18.repository, "free-autonomy-harness/fah-verify")
        self.assertEqual(verify_18.base_ref, "main")
        self.assertEqual(verify_18.head_ref, "chore/meta-review-model-order")
        self.assertEqual(verify_18.pr, 18)
        self.assertEqual(verify_18.native_checks, ("test", "verify"))
        self.assertIsNone(verify_18.issue)
        self.assertIsNone(verify_18.issue_repo)
        self.assertEqual(
            verify_18.allowed_paths,
            (
                ".github/workflows/meta-review.yml",
                "tests/test_meta_review_workflow.py",
            ),
        )
        self.assertEqual(len(verify_18.allowed_paths or ()), 2)

        policy_self54 = POLICIES["fah-manage-settings-54"]
        self.assertFalse(policy_self54.enabled)
        self.assertEqual(
            policy_self54.repository, "free-autonomy-harness/fah-manage-settings"
        )
        self.assertEqual(policy_self54.base_ref, "main")
        self.assertEqual(policy_self54.head_ref, "chore/policy-batch24-channels")
        self.assertEqual(policy_self54.pr, 54)
        self.assertEqual(policy_self54.native_checks, ("test",))
        self.assertIsNone(policy_self54.issue)
        self.assertIsNone(policy_self54.issue_repo)
        self.assertEqual(
            policy_self54.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )
        self.assertEqual(len(policy_self54.allowed_paths or ()), 2)

        self.assertNotIn(
            "fah-docs-26",
            POLICIES,
            "superseded PR #26 must not retain a trusted merge channel",
        )
        docs_25 = POLICIES["fah-docs-25"]
        self.assertFalse(docs_25.enabled)
        self.assertEqual(docs_25.repository, "free-autonomy-harness/fah-docs")
        self.assertEqual(docs_25.base_ref, "main")
        self.assertEqual(docs_25.head_ref, "docs/consolidate-capabilities-before-282")
        self.assertEqual(docs_25.pr, 25)
        self.assertEqual(docs_25.native_checks, ("docs",))
        self.assertIsNone(docs_25.issue)
        self.assertIsNone(docs_25.issue_repo)
        self.assertEqual(docs_25.allowed_paths, ("guides/CAPABILITIES.md",))
        self.assertEqual(len(docs_25.allowed_paths or ()), 1)

        verify_17 = POLICIES["fah-verify-17"]
        # Merged 2026-12-17T12:36:53Z; P6 cleanup keeps it as an audit record.
        self.assertFalse(verify_17.enabled)
        self.assertEqual(verify_17.repository, "free-autonomy-harness/fah-verify")
        self.assertEqual(verify_17.base_ref, "main")
        self.assertEqual(verify_17.head_ref, "feat/meta-review-diff-chunking")
        self.assertEqual(verify_17.pr, 17)
        self.assertEqual(verify_17.native_checks, ("test",))
        self.assertIsNone(verify_17.issue)
        self.assertIsNone(verify_17.issue_repo)
        self.assertEqual(
            verify_17.allowed_paths,
            ("scripts/meta_review.py", "tests/test_meta_review.py"),
        )
        self.assertEqual(len(verify_17.allowed_paths or ()), 2)

        verify_20 = POLICIES["fah-verify-20"]
        # PR merged; P14 cleanup keeps it as an audit record.
        self.assertFalse(verify_20.enabled)
        self.assertEqual(verify_20.repository, "free-autonomy-harness/fah-verify")
        self.assertEqual(verify_20.base_ref, "main")
        self.assertEqual(verify_20.head_ref, "feat/review-streams")
        self.assertEqual(verify_20.pr, 20)
        self.assertEqual(verify_20.native_checks, ("test", "verify"))
        self.assertIsNone(verify_20.issue)
        self.assertIsNone(verify_20.issue_repo)
        self.assertEqual(
            verify_20.allowed_paths,
            (
                ".github/workflows/meta-review.yml",
                "scripts/meta_review.py",
                "scripts/review_streams.py",
                "scripts/stream_lease.py",
                "tests/test_meta_review.py",
                "tests/test_meta_review_workflow.py",
                "tests/test_review_streams.py",
                "tests/test_stream_lease.py",
            ),
        )
        self.assertEqual(len(verify_20.allowed_paths or ()), 8)

        verify_23 = POLICIES["fah-verify-23"]
        # PR #23 merged; P9 cleanup keeps it as an audit record.
        self.assertFalse(verify_23.enabled)
        self.assertEqual(verify_23.repository, "free-autonomy-harness/fah-verify")
        self.assertEqual(verify_23.base_ref, "main")
        self.assertEqual(verify_23.head_ref, "fix/chunk-review-scope")
        self.assertEqual(verify_23.pr, 23)
        self.assertEqual(verify_23.native_checks, ("test", "verify"))
        self.assertIsNone(verify_23.issue)
        self.assertIsNone(verify_23.issue_repo)
        self.assertEqual(
            verify_23.allowed_paths,
            ("scripts/meta_review.py", "tests/test_meta_review.py"),
        )
        self.assertEqual(len(verify_23.allowed_paths or ()), 2)

        policy_self69 = POLICIES["fah-manage-settings-69"]
        # PR #69 merged; P7 cleanup keeps it as an audit record.
        self.assertFalse(policy_self69.enabled)
        self.assertEqual(
            policy_self69.repository, "free-autonomy-harness/fah-manage-settings"
        )
        self.assertEqual(policy_self69.base_ref, "main")
        self.assertEqual(policy_self69.head_ref, "chore/policy-add-wave6")
        self.assertEqual(policy_self69.pr, 69)
        self.assertEqual(policy_self69.native_checks, ("test",))
        self.assertIsNone(policy_self69.issue)
        self.assertIsNone(policy_self69.issue_repo)
        self.assertEqual(
            policy_self69.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        policy_self70 = POLICIES["fah-manage-settings-70"]
        # PR #70 merged; P8 cleanup keeps it as an audit record.
        self.assertFalse(policy_self70.enabled)
        self.assertEqual(
            policy_self70.repository, "free-autonomy-harness/fah-manage-settings"
        )
        self.assertEqual(policy_self70.base_ref, "main")
        self.assertEqual(policy_self70.head_ref, "chore/policy-add-wave7")
        self.assertEqual(policy_self70.pr, 70)
        self.assertEqual(policy_self70.native_checks, ("test",))
        self.assertIsNone(policy_self70.issue)
        self.assertIsNone(policy_self70.issue_repo)
        self.assertEqual(
            policy_self70.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        # P8 wave 8: 9 live open PRs, heads re-read from the pulls API.
        core_312 = POLICIES["fah-core-312"]
        # PR #312 merged; P11 cleanup keeps it as an audit record.
        self.assertFalse(core_312.enabled)
        self.assertEqual(core_312.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core_312.base_ref, "main")
        self.assertEqual(core_312.head_ref, "fix/news-json-three-way-merge")
        self.assertEqual(core_312.pr, 312)
        self.assertEqual(core_312.native_checks, ("test",))
        self.assertIsNone(core_312.issue)
        self.assertIsNone(core_312.issue_repo)
        self.assertEqual(
            core_312.allowed_paths,
            (
                "publish/merge.py",
                "tests/test_merge_robust.py",
            ),
        )
        self.assertEqual(len(core_312.allowed_paths or ()), 2)
        core_313 = POLICIES["fah-core-313"]
        # Disabled by channel cleanup: PR #313 merged 2026-12-20;
        # channel kept as audit record.
        self.assertFalse(core_313.enabled)
        self.assertEqual(core_313.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core_313.base_ref, "main")
        self.assertEqual(core_313.head_ref, "feat/depends-on-gate")
        self.assertEqual(core_313.pr, 313)
        self.assertEqual(core_313.native_checks, ("test",))
        self.assertIsNone(core_313.issue)
        self.assertIsNone(core_313.issue_repo)
        self.assertEqual(
            core_313.allowed_paths,
            (
                "publish/run.py",
                "scripts/deps.py",
                "scripts/dispatch.py",
                "scripts/issues_cleanup.py",
                "tests/test_deps.py",
                "tests/test_dispatch_deps.py",
                "tests/test_issues_cleanup.py",
                "tests/test_publish_deps.py",
            ),
        )
        self.assertEqual(len(core_313.allowed_paths or ()), 8)
        # fah-core-316: split A/3 of core-298.
        # PR #316 merged; P11 cleanup keeps it as an audit record.
        core_316 = POLICIES["fah-core-316"]
        self.assertFalse(core_316.enabled)
        self.assertEqual(core_316.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core_316.base_ref, "main")
        self.assertEqual(core_316.head_ref, "feat/298-split-a")
        self.assertEqual(core_316.pr, 316)
        self.assertEqual(core_316.native_checks, ("test",))
        self.assertIsNone(core_316.issue)
        self.assertIsNone(core_316.issue_repo)
        self.assertEqual(
            core_316.allowed_paths,
            (
                "scripts/common.py",
                "scripts/dispatch.py",
                "scripts/notify.py",
                "scripts/resume.py",
                "tests/test_common.py",
                "tests/test_dispatch_comment_rescue.py",
                "tests/test_dispatch_dry_run.py",
                "tests/test_dispatch_extra_review.py",
                "tests/test_dispatch_slots.py",
                "tests/test_dispatch_triage.py",
                "tests/test_flow.py",
                "tests/test_freellmapi_llm.py",
                "tests/test_idle_watchdog.py",
                "tests/test_publish.py",
                "tests/test_resume_publish.py",
                "tests/test_resume_review_fixes.py",
                "tests/test_safe_exit.py",
                "tests/test_target_register.py",
            ),
        )
        self.assertEqual(len(core_316.allowed_paths or ()), 18)
        # fah-core-317: split B/3 of core-298; rebased on main after #316
        # merged: paths are the exact Files API set on head 9dbb3bfa (19
        # files; the stacked-squash union A-files are removed by P11).
        core_317 = POLICIES["fah-core-317"]
        # PR merged; P14 cleanup keeps it as an audit record.
        self.assertFalse(core_317.enabled)
        self.assertEqual(core_317.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core_317.base_ref, "main")
        self.assertEqual(core_317.head_ref, "feat/298-split-b")
        self.assertEqual(core_317.pr, 317)
        self.assertEqual(core_317.native_checks, ("test",))
        self.assertIsNone(core_317.issue)
        self.assertIsNone(core_317.issue_repo)
        self.assertEqual(
            core_317.allowed_paths,
            (
                ".github/workflows/give-up.yml",
                ".github/workflows/publish.yml",
                "publish/run.py",
                "scripts/bootstrap_labels.py",
                "scripts/common.py",
                "scripts/give_up.py",
                "scripts/issues_cleanup.py",
                "scripts/progress_check.py",
                "tests/test_common.py",
                "tests/test_flow.py",
                "tests/test_give_up_workflow.py",
                "tests/test_issues_cleanup.py",
                "tests/test_kernel_auto_merge.py",
                "tests/test_merge_robust.py",
                "tests/test_merge_summary.py",
                "tests/test_premerge_hardening_integration.py",
                "tests/test_progress_check.py",
                "tests/test_publish_stagnation.py",
                "tests/test_safe_exit.py",
            ),
        )
        self.assertEqual(len(core_317.allowed_paths or ()), 19)
        # fah-core-318: split C/3 of core-298; rebased/narrowed after split-B
        # landed (#317): paths are the exact live pulls/318/files set.
        core_318 = POLICIES["fah-core-318"]
        # PR #318 merged; P16 cleanup keeps it as an audit record.
        self.assertFalse(core_318.enabled)
        self.assertEqual(core_318.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core_318.base_ref, "main")
        self.assertEqual(core_318.head_ref, "feat/298-split-c")
        self.assertEqual(core_318.pr, 318)
        self.assertEqual(core_318.native_checks, ("test",))
        self.assertIsNone(core_318.issue)
        self.assertIsNone(core_318.issue_repo)
        self.assertEqual(
            core_318.allowed_paths,
            ("publish/run.py", "tests/test_safe_exit.py"),
        )
        self.assertEqual(len(core_318.allowed_paths or ()), 2)
        # fah-shell-30: memory-publish stack PR-B; rebased on main after parent #26 merged.
        shell_30 = POLICIES["fah-shell-30"]
        # PR #30 merged; P9 cleanup keeps it as an audit record.
        self.assertFalse(shell_30.enabled)
        self.assertEqual(shell_30.repository, "free-autonomy-harness/fah-shell")
        self.assertEqual(shell_30.base_ref, "main")
        self.assertEqual(shell_30.head_ref, "feat/shell-memory-pr-b")
        self.assertEqual(shell_30.pr, 30)
        self.assertEqual(shell_30.native_checks, ("unit", "parity"))
        self.assertIsNone(shell_30.issue)
        self.assertIsNone(shell_30.issue_repo)
        self.assertEqual(
            shell_30.allowed_paths,
            (
                "README.md",
                "scripts/publish_lessons.py",
                "tests/test_publish_lessons.py",
            ),
        )
        self.assertEqual(len(shell_30.allowed_paths or ()), 3)
        # fah-shell-29: memory-publish stack PR-C; rebased on main after parent #26 merged.
        shell_29 = POLICIES["fah-shell-29"]
        # PR #29 merged; P9 cleanup keeps it as an audit record.
        self.assertFalse(shell_29.enabled)
        self.assertEqual(shell_29.repository, "free-autonomy-harness/fah-shell")
        self.assertEqual(shell_29.base_ref, "main")
        self.assertEqual(shell_29.head_ref, "feat/shell-memory-pr-c")
        self.assertEqual(shell_29.pr, 29)
        self.assertEqual(shell_29.native_checks, ("unit", "parity"))
        self.assertIsNone(shell_29.issue)
        self.assertIsNone(shell_29.issue_repo)
        self.assertEqual(
            shell_29.allowed_paths,
            (
                ".github/workflows/memory-publish.yml",
                "tests/test_memory_publish_workflow.py",
            ),
        )
        self.assertEqual(len(shell_29.allowed_paths or ()), 2)
        console_36 = POLICIES["fah-console-36"]
        # PR #36 merged; P9 cleanup keeps it as an audit record.
        self.assertFalse(console_36.enabled)
        self.assertEqual(console_36.repository, "free-autonomy-harness/fah-console")
        self.assertEqual(console_36.base_ref, "main")
        self.assertEqual(console_36.head_ref, "feat/t85-console-const-dedup")
        self.assertEqual(console_36.pr, 36)
        self.assertEqual(console_36.native_checks, ("test",))
        self.assertIsNone(console_36.issue)
        self.assertIsNone(console_36.issue_repo)
        self.assertEqual(
            console_36.allowed_paths,
            (
                "src/repositoryTasks.test.ts",
                "src/runs.test.ts",
            ),
        )
        self.assertEqual(len(console_36.allowed_paths or ()), 2)
        console_37 = POLICIES["fah-console-37"]
        # PR #37 merged; P9 cleanup keeps it as an audit record.
        self.assertFalse(console_37.enabled)
        self.assertEqual(console_37.repository, "free-autonomy-harness/fah-console")
        self.assertEqual(console_37.base_ref, "main")
        self.assertEqual(console_37.head_ref, "feat/console-logo-starfield")
        self.assertEqual(console_37.pr, 37)
        self.assertEqual(console_37.native_checks, ("test",))
        self.assertIsNone(console_37.issue)
        self.assertIsNone(console_37.issue_repo)
        self.assertEqual(
            console_37.allowed_paths,
            (
                "app.browser.e2e.ts",
                "index.html",
                "public/logo.svg",
                "src/components/ConsolePage.tsx",
                "src/components/LoginPage.tsx",
                "src/main.tsx",
                "src/space.css",
            ),
        )
        self.assertEqual(len(console_37.allowed_paths or ()), 7)

        work_42 = POLICIES["fah-work-42"]
        # PR #42 merged; P8 cleanup keeps it as an audit record.
        self.assertFalse(work_42.enabled)
        self.assertEqual(work_42.repository, "free-autonomy-harness/fah-work")
        self.assertEqual(work_42.head_ref, "fix/testuser-recreate-guard-followup")
        self.assertEqual(work_42.pr, 42)
        self.assertEqual(work_42.native_checks, ("test",))
        self.assertEqual(
            work_42.allowed_paths,
            ("scripts/test_user_requests.py", "tests/test_test_user_requests.py"),
        )

        policy_self71 = POLICIES["fah-manage-settings-71"]
        # PR #71 merged; P9 cleanup keeps it as an audit record.
        self.assertFalse(policy_self71.enabled)
        self.assertEqual(
            policy_self71.repository, "free-autonomy-harness/fah-manage-settings"
        )
        self.assertEqual(policy_self71.base_ref, "main")
        self.assertEqual(policy_self71.head_ref, "chore/policy-add-wave8")
        self.assertEqual(policy_self71.pr, 71)
        self.assertEqual(policy_self71.native_checks, ("test",))
        self.assertIsNone(policy_self71.issue)
        self.assertIsNone(policy_self71.issue_repo)
        self.assertEqual(
            policy_self71.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        # P9 live cleanup: merged PRs remain as disabled audit records.
        connection_7 = POLICIES["fah-connection-7"]
        self.assertFalse(connection_7.enabled)
        self.assertEqual(
            connection_7.repository, "free-autonomy-harness/fah-connection"
        )
        self.assertEqual(connection_7.base_ref, "main")
        self.assertEqual(connection_7.head_ref, "feat/event-store-module-registry")
        self.assertEqual(connection_7.pr, 7)
        self.assertEqual(connection_7.native_checks, ("test",))
        self.assertIsNone(connection_7.issue)
        self.assertIsNone(connection_7.issue_repo)
        self.assertEqual(
            connection_7.allowed_paths,
            (
                "fah_connection/event_store.py",
                "fah_connection/event_store.schema.json",
                "tests/test_event_store.py",
                "tests/test_repository_dispatch.py",
            ),
        )
        shell_27 = POLICIES["fah-shell-27"]
        self.assertFalse(shell_27.enabled)
        self.assertEqual(shell_27.repository, "free-autonomy-harness/fah-shell")
        self.assertEqual(shell_27.base_ref, "main")
        self.assertEqual(shell_27.head_ref, "feat/harness2-candidate-report")
        self.assertEqual(shell_27.pr, 27)
        self.assertEqual(shell_27.native_checks, ("unit", "parity"))
        self.assertIsNone(shell_27.issue)
        self.assertIsNone(shell_27.issue_repo)
        self.assertEqual(
            shell_27.allowed_paths,
            ("scripts/candidate_report.py", "tests/test_candidate_report.py"),
        )
        shell_28 = POLICIES["fah-shell-28"]
        self.assertFalse(shell_28.enabled)
        self.assertEqual(shell_28.repository, "free-autonomy-harness/fah-shell")
        self.assertEqual(shell_28.base_ref, "main")
        self.assertEqual(shell_28.head_ref, "feat/jobbench-adapter")
        self.assertEqual(shell_28.pr, 28)
        self.assertEqual(shell_28.native_checks, ("unit", "parity"))
        self.assertIsNone(shell_28.issue)
        self.assertIsNone(shell_28.issue_repo)
        self.assertEqual(
            shell_28.allowed_paths,
            (
                "benchmarks/jobbench-v1/tasks.json",
                "scripts/harness_bench.py",
                "tests/test_harness_bench.py",
            ),
        )
        shell_31 = POLICIES["fah-shell-31"]
        self.assertFalse(shell_31.enabled)
        self.assertEqual(shell_31.repository, "free-autonomy-harness/fah-shell")
        self.assertEqual(shell_31.base_ref, "main")
        self.assertEqual(shell_31.head_ref, "chore/t82-parity-pin-bump")
        self.assertEqual(shell_31.pr, 31)
        self.assertEqual(shell_31.native_checks, ("unit", "parity"))
        self.assertIsNone(shell_31.issue)
        self.assertIsNone(shell_31.issue_repo)
        self.assertEqual(
            shell_31.allowed_paths,
            (".github/workflows/test.yml",),
        )
        shell_26 = POLICIES["fah-shell-26"]
        self.assertFalse(shell_26.enabled)
        self.assertEqual(shell_26.repository, "free-autonomy-harness/fah-shell")
        self.assertEqual(shell_26.base_ref, "main")
        self.assertEqual(shell_26.head_ref, "feat/shell-memory-f3")
        self.assertEqual(shell_26.pr, 26)
        self.assertEqual(shell_26.native_checks, ("unit", "parity"))
        self.assertIsNone(shell_26.issue)
        self.assertIsNone(shell_26.issue_repo)
        self.assertEqual(
            shell_26.allowed_paths,
            (
                ".github/workflows/memory-publish.yml",
                "README.md",
                "tests/test_memory_publish_workflow.py",
            ),
        )
        console_35 = POLICIES["fah-console-35"]
        self.assertFalse(console_35.enabled)
        self.assertEqual(console_35.repository, "free-autonomy-harness/fah-console")
        self.assertEqual(console_35.base_ref, "main")
        self.assertEqual(console_35.head_ref, "chore/console-20-leftovers")
        self.assertEqual(console_35.pr, 35)
        self.assertEqual(console_35.native_checks, ("test",))
        self.assertIsNone(console_35.issue)
        self.assertIsNone(console_35.issue_repo)
        self.assertEqual(
            console_35.allowed_paths,
            (
                "src/components/CreateRepositoryForm.tsx",
                "src/repositoryTasks.ts",
                "src/runs.ts",
                "src/styles.css",
            ),
        )

        # P9 existing-channel update: live Files API still equals this exact
        # 26-file allow-list on the verified head.
        work_22 = POLICIES["fah-work-22"]
        # Disabled by channel cleanup: PR #22 merged 2026-12-19;
        # channel kept as audit record.
        self.assertFalse(work_22.enabled)
        self.assertEqual(work_22.repository, "free-autonomy-harness/fah-work")
        self.assertEqual(work_22.base_ref, "main")
        self.assertEqual(work_22.head_ref, "fix/work-workflows-review")
        self.assertEqual(work_22.pr, 22)
        self.assertEqual(work_22.native_checks, ("test",))
        self.assertIsNone(work_22.issue)
        self.assertIsNone(work_22.issue_repo)
        self.assertEqual(
            work_22.allowed_paths,
            (
                ".github/workflows/agent.yml",
                ".github/workflows/check-models.yml",
                ".github/workflows/ci.yml",
                ".github/workflows/cost-report.yml",
                ".github/workflows/lessons-extract.yml",
                ".github/workflows/notify.yml",
                ".github/workflows/provider-smoke.yml",
                ".github/workflows/test-user.yml",
                "scripts/publish_smoke.py",
                "scripts/repo_scope.py",
                "scripts/resolve_token_repos.py",
                "tests/test_agent_memory_mode.py",
                "tests/test_agent_token_scope.py",
                "tests/test_chain.py",
                "tests/test_check_models_routes.py",
                "tests/test_cost_report_workflow.py",
                "tests/test_en_prompt_ru_response.py",
                "tests/test_freellmapi.py",
                "tests/test_gitleaks_gate.py",
                "tests/test_key_slots.py",
                "tests/test_notify_integrations.py",
                "tests/test_provider_smoke.py",
                "tests/test_publish_smoke.py",
                "tests/test_repo_scope.py",
                "tests/test_resolve_token_repos.py",
                "tests/test_workflows_review.py",
            ),
        )
        self.assertEqual(len(work_22.allowed_paths or ()), 26)

        # P9 wave 9: four live open PRs re-read from pulls/files/check-runs.
        core_319 = POLICIES["fah-core-319"]
        # PR #319 merged; P11 cleanup keeps it as an audit record.
        self.assertFalse(core_319.enabled)
        self.assertEqual(core_319.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core_319.base_ref, "main")
        self.assertEqual(core_319.head_ref, "fix/usage-cost-unknown")
        self.assertEqual(core_319.pr, 319)
        self.assertEqual(core_319.native_checks, ("test",))
        self.assertIsNone(core_319.issue)
        self.assertIsNone(core_319.issue_repo)
        self.assertEqual(
            core_319.allowed_paths,
            ("scripts/usage.py", "tests/test_usage.py"),
        )
        self.assertEqual(len(core_319.allowed_paths or ()), 2)

        work_45 = POLICIES["fah-work-45"]
        # Disabled by channel cleanup: PR #45 merged 2026-12-19;
        # channel kept as audit record.
        self.assertFalse(work_45.enabled)
        self.assertEqual(work_45.repository, "free-autonomy-harness/fah-work")
        self.assertEqual(work_45.base_ref, "main")
        self.assertEqual(work_45.head_ref, "fix/t74-test-user-guard")
        self.assertEqual(work_45.pr, 45)
        self.assertEqual(work_45.native_checks, ("test",))
        self.assertIsNone(work_45.issue)
        self.assertIsNone(work_45.issue_repo)
        self.assertEqual(
            work_45.allowed_paths,
            (
                "scripts/test_user.py",
                "tests/test_test_user.py",
                "tests/test_test_user_requests.py",
            ),
        )
        self.assertEqual(len(work_45.allowed_paths or ()), 3)

        docs_29 = POLICIES["fah-docs-29"]
        # PR #29 merged; P11 cleanup keeps it as an audit record.
        self.assertFalse(docs_29.enabled)
        self.assertEqual(docs_29.repository, "free-autonomy-harness/fah-docs")
        self.assertEqual(docs_29.base_ref, "main")
        self.assertEqual(docs_29.head_ref, "docs/port-core-deltas-before-282")
        self.assertEqual(docs_29.pr, 29)
        self.assertEqual(docs_29.native_checks, ("docs",))
        self.assertIsNone(docs_29.issue)
        self.assertIsNone(docs_29.issue_repo)
        self.assertEqual(
            docs_29.allowed_paths,
            ("runbooks/operator-runbook.md",),
        )
        self.assertEqual(len(docs_29.allowed_paths or ()), 1)

        verify_25 = POLICIES["fah-verify-25"]
        # PR #25 merged; P11 cleanup keeps it as an audit record.
        self.assertFalse(verify_25.enabled)
        self.assertEqual(verify_25.repository, "free-autonomy-harness/fah-verify")
        self.assertEqual(verify_25.base_ref, "main")
        self.assertEqual(verify_25.head_ref, "feat/verify-q2-key")
        self.assertEqual(verify_25.pr, 25)
        self.assertEqual(verify_25.native_checks, ("test", "verify"))
        self.assertIsNone(verify_25.issue)
        self.assertIsNone(verify_25.issue_repo)
        self.assertEqual(
            verify_25.allowed_paths,
            (
                ".github/workflows/meta-review.yml",
                "fah.config.yml",
                "scripts/nvidia_key.py",
                "tests/test_nvidia_key.py",
            ),
        )
        self.assertEqual(len(verify_25.allowed_paths or ()), 4)

        console_40 = POLICIES["fah-console-40"]
        # PR #40 merged; P10 cleanup keeps it as an audit record.
        self.assertFalse(console_40.enabled)
        self.assertEqual(console_40.repository, "free-autonomy-harness/fah-console")
        self.assertEqual(console_40.base_ref, "main")
        self.assertEqual(console_40.head_ref, "feat/console-logo-jpg")
        self.assertEqual(console_40.pr, 40)
        self.assertEqual(console_40.native_checks, ("test",))
        self.assertIsNone(console_40.issue)
        self.assertIsNone(console_40.issue_repo)
        self.assertEqual(
            console_40.allowed_paths,
            (
                "index.html",
                "src/components/ConsolePage.tsx",
                "src/components/LoginPage.tsx",
            ),
        )
        self.assertEqual(len(console_40.allowed_paths or ()), 3)

        policy_self72 = POLICIES["fah-manage-settings-72"]
        # PR #72 merged; P10 cleanup keeps it as an audit record.
        self.assertFalse(policy_self72.enabled)
        self.assertEqual(
            policy_self72.repository, "free-autonomy-harness/fah-manage-settings"
        )
        self.assertEqual(policy_self72.base_ref, "main")
        self.assertEqual(policy_self72.head_ref, "chore/policy-add-wave9")
        self.assertEqual(policy_self72.pr, 72)
        self.assertEqual(policy_self72.native_checks, ("test",))
        self.assertIsNone(policy_self72.issue)
        self.assertIsNone(policy_self72.issue_repo)
        self.assertEqual(
            policy_self72.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        # P10 wave 10: live open PRs re-read from pulls/files/check-runs.
        manage_67 = POLICIES["fah-manage-settings-67"]
        # PR merged; P14 cleanup keeps it as an audit record.
        self.assertFalse(manage_67.enabled)
        self.assertEqual(
            manage_67.repository, "free-autonomy-harness/fah-manage-settings"
        )
        self.assertEqual(manage_67.base_ref, "main")
        self.assertEqual(manage_67.head_ref, "feat/channel-gen-mvp")
        self.assertEqual(manage_67.pr, 67)
        self.assertEqual(manage_67.native_checks, ("test",))
        self.assertIsNone(manage_67.issue)
        self.assertIsNone(manage_67.issue_repo)
        self.assertEqual(
            manage_67.allowed_paths,
            ("scripts/channel_gen.py", "tests/test_channel_gen.py"),
        )
        self.assertEqual(len(manage_67.allowed_paths or ()), 2)

        work_49 = POLICIES["fah-work-49"]
        # PR #49 merged; P11 cleanup keeps it as an audit record.
        self.assertFalse(work_49.enabled)
        self.assertEqual(work_49.repository, "free-autonomy-harness/fah-work")
        self.assertEqual(work_49.base_ref, "main")
        self.assertEqual(work_49.head_ref, "feat/dynamic-q2-test-user")
        self.assertEqual(work_49.pr, 49)
        self.assertEqual(work_49.native_checks, ("test",))
        self.assertIsNone(work_49.issue)
        self.assertIsNone(work_49.issue_repo)
        self.assertEqual(
            work_49.allowed_paths,
            (
                ".github/workflows/test-user.yml",
                "fah.config.yml",
                "scripts/key_slots.py",
                "tests/test_key_slots.py",
            ),
        )
        self.assertEqual(len(work_49.allowed_paths or ()), 4)

        policy_self73 = POLICIES["fah-manage-settings-73"]
        # PR #73 merged; P11 cleanup keeps it as an audit record.
        self.assertFalse(policy_self73.enabled)
        self.assertEqual(
            policy_self73.repository, "free-autonomy-harness/fah-manage-settings"
        )
        self.assertEqual(policy_self73.base_ref, "main")
        self.assertEqual(policy_self73.head_ref, "chore/policy-add-wave10")
        self.assertEqual(policy_self73.pr, 73)
        self.assertEqual(policy_self73.native_checks, ("test",))
        self.assertIsNone(policy_self73.issue)
        self.assertIsNone(policy_self73.issue_repo)
        self.assertEqual(
            policy_self73.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        # P11 wave 11: live open PRs re-read from pulls/files/check-runs.
        core_207 = POLICIES["core-207"]
        # PR merged; P14 cleanup keeps it as an audit record.
        self.assertFalse(core_207.enabled)
        self.assertEqual(core_207.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core_207.base_ref, "main")
        self.assertEqual(core_207.head_ref, "feat/bench-manifest-schema")
        self.assertEqual(core_207.pr, 207)
        self.assertEqual(core_207.native_checks, ("test",))
        self.assertIsNone(core_207.issue)
        self.assertIsNone(core_207.issue_repo)
        self.assertEqual(
            core_207.allowed_paths,
            ("scripts/bench_manifest.py", "tests/test_bench_manifest.py"),
        )
        self.assertEqual(len(core_207.allowed_paths or ()), 2)

        core_264 = POLICIES["core-264"]
        # PR merged; P14 cleanup keeps it as an audit record.
        self.assertFalse(core_264.enabled)
        self.assertEqual(core_264.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core_264.base_ref, "main")
        self.assertEqual(core_264.head_ref, "feat/ab-quality-score2")
        self.assertEqual(core_264.pr, 264)
        self.assertEqual(core_264.native_checks, ("test",))
        self.assertIsNone(core_264.issue)
        self.assertIsNone(core_264.issue_repo)
        self.assertEqual(
            core_264.allowed_paths,
            (
                "scripts/quality.py",
                "scripts/quality_judge.py",
                "tests/test_quality.py",
                "tests/test_quality_judge.py",
            ),
        )
        self.assertEqual(len(core_264.allowed_paths or ()), 4)

        docs_30 = POLICIES["fah-docs-30"]
        # Disabled by channel cleanup: PR #30 merged 2026-12-19;
        # channel kept as audit record.
        self.assertFalse(docs_30.enabled)
        self.assertEqual(docs_30.repository, "free-autonomy-harness/fah-docs")
        self.assertEqual(docs_30.base_ref, "main")
        self.assertEqual(docs_30.head_ref, "docs/t80-owner-touch-inventory")
        self.assertEqual(docs_30.pr, 30)
        self.assertEqual(docs_30.native_checks, ("docs",))
        self.assertIsNone(docs_30.issue)
        self.assertIsNone(docs_30.issue_repo)
        self.assertEqual(
            docs_30.allowed_paths,
            ("runbooks/operator-runbook.md",),
        )
        self.assertEqual(len(docs_30.allowed_paths or ()), 1)

        manage_55 = POLICIES["fah-manage-settings-55"]
        # PR merged; P14 cleanup keeps it as an audit record.
        self.assertFalse(manage_55.enabled)
        self.assertEqual(
            manage_55.repository, "free-autonomy-harness/fah-manage-settings"
        )
        self.assertEqual(manage_55.base_ref, "main")
        self.assertEqual(manage_55.head_ref, "feat/declarative-p2-no-report-mode")
        self.assertEqual(manage_55.pr, 55)
        self.assertEqual(manage_55.native_checks, ("test",))
        self.assertIsNone(manage_55.issue)
        self.assertIsNone(manage_55.issue_repo)
        self.assertEqual(
            manage_55.allowed_paths,
            (
                "README.md",
                "docs/agent-guide.md",
                "scripts/reconcile.py",
                "tests/test_reconcile.py",
            ),
        )
        self.assertEqual(len(manage_55.allowed_paths or ()), 4)

        policy_self74 = POLICIES["fah-manage-settings-74"]
        # PR #74 merged; P12 cleanup keeps it as an audit record.
        self.assertFalse(policy_self74.enabled)
        self.assertEqual(
            policy_self74.repository, "free-autonomy-harness/fah-manage-settings"
        )
        self.assertEqual(policy_self74.base_ref, "main")
        self.assertEqual(policy_self74.head_ref, "chore/policy-wave11")
        self.assertEqual(policy_self74.pr, 74)
        self.assertEqual(policy_self74.native_checks, ("test",))
        self.assertIsNone(policy_self74.issue)
        self.assertIsNone(policy_self74.issue_repo)
        self.assertEqual(
            policy_self74.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        # P12 wave 12: live open PRs re-read from pulls/files/check-runs.
        core_193 = POLICIES["fah-core-193"]
        # PR #193 merged; P16 cleanup keeps it as an audit record.
        self.assertFalse(core_193.enabled)
        self.assertEqual(core_193.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core_193.base_ref, "main")
        self.assertEqual(core_193.head_ref, "fix/repo-create-hardening")
        self.assertEqual(core_193.pr, 193)
        self.assertEqual(core_193.native_checks, ("test",))
        self.assertIsNone(core_193.issue)
        self.assertIsNone(core_193.issue_repo)
        self.assertEqual(
            core_193.allowed_paths,
            (
                "scripts/dispatch.py",
                "tests/test_dispatch_extra_review.py",
                "tests/test_dispatch_triage.py",
                "tests/test_target_register.py",
            ),
        )
        self.assertEqual(len(core_193.allowed_paths or ()), 4)

        work_50 = POLICIES["fah-work-50"]
        self.assertFalse(work_50.enabled)
        self.assertEqual(work_50.repository, "free-autonomy-harness/fah-work")
        self.assertEqual(work_50.base_ref, "main")
        self.assertEqual(work_50.head_ref, "fix/a29-freellmapi-transcript-mode")
        self.assertEqual(work_50.pr, 50)
        self.assertEqual(work_50.native_checks, ("test",))
        self.assertIsNone(work_50.issue)
        self.assertIsNone(work_50.issue_repo)
        self.assertEqual(
            work_50.allowed_paths,
            ("scripts/run_chain.py", "tests/test_chain.py"),
        )
        self.assertEqual(len(work_50.allowed_paths or ()), 2)

        manage_75 = POLICIES["fah-manage-settings-75"]
        # Disabled by channel cleanup: PR #75 merged 2026-12-19;
        # channel kept as audit record.
        self.assertFalse(manage_75.enabled)
        self.assertEqual(
            manage_75.repository, "free-autonomy-harness/fah-manage-settings"
        )
        self.assertEqual(manage_75.base_ref, "main")
        self.assertEqual(manage_75.head_ref, "feat/channel-gen-pr2")
        self.assertEqual(manage_75.pr, 75)
        self.assertEqual(manage_75.native_checks, ("test",))
        self.assertIsNone(manage_75.issue)
        self.assertIsNone(manage_75.issue_repo)
        self.assertEqual(
            manage_75.allowed_paths,
            ("scripts/channel_gen.py", "tests/test_channel_gen.py"),
        )
        self.assertEqual(len(manage_75.allowed_paths or ()), 2)

        core_326 = POLICIES["fah-core-326"]
        # PR merged; P14 cleanup keeps it as an audit record.
        self.assertFalse(core_326.enabled)
        self.assertEqual(core_326.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core_326.base_ref, "main")
        self.assertEqual(core_326.head_ref, "fix/dispatch-unlabelled-intake")
        self.assertEqual(core_326.pr, 326)
        self.assertEqual(core_326.native_checks, ("test",))
        self.assertIsNone(core_326.issue)
        self.assertIsNone(core_326.issue_repo)
        self.assertEqual(
            core_326.allowed_paths,
            (
                ".github/workflows/dispatch.yml",
                "scripts/intake_untriaged.py",
                "tests/test_intake_untriaged.py",
                "tests/test_dispatch_triggers.py",
            ),
        )
        self.assertEqual(len(core_326.allowed_paths or ()), 4)

        policy_self76 = POLICIES["fah-manage-settings-76"]
        # PR merged; P14 cleanup keeps it as an audit record.
        self.assertFalse(policy_self76.enabled)
        self.assertEqual(
            policy_self76.repository, "free-autonomy-harness/fah-manage-settings"
        )
        self.assertEqual(policy_self76.base_ref, "main")
        self.assertEqual(policy_self76.head_ref, "chore/policy-wave12")
        self.assertEqual(policy_self76.pr, 76)
        self.assertEqual(policy_self76.native_checks, ("test",))
        self.assertIsNone(policy_self76.issue)
        self.assertIsNone(policy_self76.issue_repo)
        self.assertEqual(
            policy_self76.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )
        self.assertEqual(len(policy_self76.allowed_paths or ()), 2)

        policy_self53 = POLICIES["fah-manage-settings-53"]
        self.assertFalse(policy_self53.enabled)
        self.assertEqual(
            policy_self53.repository, "free-autonomy-harness/fah-manage-settings"
        )
        self.assertEqual(policy_self53.base_ref, "main")
        self.assertEqual(policy_self53.head_ref, "chore/policy-batch23-channels")
        self.assertEqual(policy_self53.pr, 53)
        self.assertEqual(policy_self53.native_checks, ("test",))
        self.assertIsNone(policy_self53.issue)
        self.assertIsNone(policy_self53.issue_repo)
        self.assertEqual(
            policy_self53.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )
        self.assertEqual(len(policy_self53.allowed_paths or ()), 2)

        policy_self49 = POLICIES["fah-manage-settings-49"]
        self.assertFalse(policy_self49.enabled)
        self.assertEqual(
            policy_self49.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self49.base_ref, "main")
        self.assertEqual(policy_self49.head_ref, "chore/policy-batch18-channels")
        self.assertEqual(policy_self49.pr, 49)
        self.assertEqual(policy_self49.native_checks, ("test",))
        self.assertIsNone(policy_self49.issue)
        self.assertIsNone(policy_self49.issue_repo)
        self.assertEqual(
            policy_self49.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        connection_5 = POLICIES["fah-connection-5"]
        self.assertFalse(connection_5.enabled)
        self.assertEqual(connection_5.repository, "free-autonomy-harness/fah-connection")
        self.assertEqual(connection_5.base_ref, "main")
        self.assertEqual(connection_5.head_ref, "fix/bus-delivery-recovery")
        self.assertEqual(connection_5.pr, 5)
        self.assertEqual(connection_5.native_checks, ("test",))
        self.assertIsNone(connection_5.issue)
        self.assertIsNone(connection_5.issue_repo)
        self.assertEqual(
            connection_5.allowed_paths,
            (
                ".gitignore",
                "README.md",
                "connectors/telegram/send.py",
                "connectors/telegram/test_send.py",
                "fah_connection/bus.py",
                "fah_connection/event_store.py",
                "fah_connection/modules.py",
                "tests/support.py",
                "tests/test_bus.py",
                "tests/test_event_store.py",
            ),
        )
        self.assertEqual(len(connection_5.allowed_paths or ()), 10)

        core_273 = POLICIES["core-273"]
        self.assertFalse(core_273.enabled)
        self.assertEqual(core_273.repository, "free-autonomy-harness/fah-core")
        self.assertEqual(core_273.base_ref, "main")
        self.assertEqual(core_273.head_ref, "fix/health-progress-review")
        self.assertEqual(core_273.pr, 273)
        self.assertEqual(core_273.native_checks, ("test",))
        self.assertIsNone(core_273.issue)
        self.assertIsNone(core_273.issue_repo)
        self.assertEqual(
            core_273.allowed_paths,
            (
                ".github/workflows/resume.yml",
                "scripts/common.py",
                "scripts/health.py",
                "scripts/progress_check.py",
                "scripts/resume.py",
                "scripts/state.py",
                "tests/test_dispatch_dry_run.py",
                "tests/test_flow.py",
                "tests/test_health_review_fixes.py",
                "tests/test_progress_check.py",
                "tests/test_resume_review_fixes.py",
                "tests/test_state_script.py",
            ),
        )
        self.assertEqual(len(core_273.allowed_paths or ()), 12)

        work_33 = POLICIES["fah-work-33"]
        self.assertFalse(work_33.enabled)
        self.assertEqual(work_33.repository, "free-autonomy-harness/fah-work")
        self.assertEqual(work_33.base_ref, "main")
        self.assertEqual(work_33.head_ref, "fix/run-chain-hermes-flags")
        self.assertEqual(work_33.pr, 33)
        self.assertEqual(work_33.native_checks, ("test",))
        self.assertIsNone(work_33.issue)
        self.assertIsNone(work_33.issue_repo)
        self.assertEqual(
            work_33.allowed_paths,
            (
                ".github/workflows/check-models.yml",
                "scripts/run_chain.py",
                "scripts/subagent_coding.py",
                "tests/test_chain.py",
                "tests/test_coding_subagent.py",
                "tests/test_freellmapi.py",
            ),
        )
        self.assertEqual(len(work_33.allowed_paths or ()), 6)

        policy_self51 = POLICIES["fah-manage-settings-51"]
        self.assertFalse(policy_self51.enabled)
        self.assertEqual(
            policy_self51.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self51.base_ref, "main")
        self.assertEqual(policy_self51.head_ref, "chore/policy-batch20-channels")
        self.assertEqual(policy_self51.pr, 51)
        self.assertEqual(policy_self51.native_checks, ("test",))
        self.assertIsNone(policy_self51.issue)
        self.assertIsNone(policy_self51.issue_repo)
        self.assertEqual(
            policy_self51.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

        shell_16 = POLICIES["fah-shell-16"]
        self.assertFalse(shell_16.enabled)
        self.assertEqual(shell_16.repository, "free-autonomy-harness/fah-shell")
        self.assertEqual(shell_16.base_ref, "main")
        self.assertEqual(shell_16.head_ref, "fix/shell-review")
        self.assertEqual(shell_16.pr, 16)
        self.assertEqual(shell_16.native_checks, ("unit",))
        self.assertIsNone(shell_16.issue)
        self.assertIsNone(shell_16.issue_repo)
        self.assertEqual(
            shell_16.allowed_paths,
            (
                "README.md",
                "scripts/ab_report.py",
                "scripts/ab_support.py",
                "scripts/extract_lesson.py",
                "scripts/harness2_lab.sh",
                "scripts/harness2_report.py",
                "scripts/publish_lessons.py",
                "scripts/shell_support.py",
                "scripts/structured_memory.py",
                "tests/test_ab_report.py",
                "tests/test_extract_lesson.py",
                "tests/test_harness2_lab_workflow.py",
                "tests/test_harness2_report.py",
                "tests/test_memory_workflow.py",
                "tests/test_publish_lessons.py",
                "tests/test_shell_support.py",
                "tests/test_structured_memory.py",
            ),
        )
        self.assertEqual(len(shell_16.allowed_paths or ()), 17)

        policy_self50 = POLICIES["fah-manage-settings-50"]
        self.assertFalse(policy_self50.enabled)
        self.assertEqual(
            policy_self50.repository,
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(policy_self50.base_ref, "main")
        self.assertEqual(policy_self50.head_ref, "chore/policy-batch19-channels")
        self.assertEqual(policy_self50.pr, 50)
        self.assertEqual(policy_self50.native_checks, ("test",))
        self.assertIsNone(policy_self50.issue)
        self.assertIsNone(policy_self50.issue_repo)
        self.assertEqual(
            policy_self50.allowed_paths,
            ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py"),
        )

    def test_unknown_channel_is_rejected(self) -> None:
        with self.assertRaises(mdm.ManualDevMergeError):
            mdm.get_channel(POLICIES, "does-not-exist")

    def test_manifest_rejects_unknown_and_missing_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "policy.yml"
            raw = yaml.safe_load(MANIFEST.read_text(encoding="utf-8"))
            raw["unexpected"] = True
            path.write_text(yaml.safe_dump(raw), encoding="utf-8")
            with self.assertRaises(mdm.ManualDevMergeError):
                mdm.load_policy(path)

            raw = yaml.safe_load(MANIFEST.read_text(encoding="utf-8"))
            del raw["channels"]["fah-shell-1"]["head_ref"]
            path.write_text(yaml.safe_dump(raw), encoding="utf-8")
            with self.assertRaises(mdm.ManualDevMergeError):
                mdm.load_policy(path)

            raw = yaml.safe_load(MANIFEST.read_text(encoding="utf-8"))
            raw["channels"]["fah-shell-1"]["unexpected"] = "x"
            path.write_text(yaml.safe_dump(raw), encoding="utf-8")
            with self.assertRaises(mdm.ManualDevMergeError):
                mdm.load_policy(path)

    def test_issue_context_must_be_complete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "policy.yml"
            raw = yaml.safe_load(MANIFEST.read_text(encoding="utf-8"))
            raw["channels"]["core-238"]["issue_repo"] = None
            path.write_text(yaml.safe_dump(raw), encoding="utf-8")
            with self.assertRaises(mdm.ManualDevMergeError):
                mdm.load_policy(path)

    def test_manifest_rejects_wrong_scalar_types(self) -> None:
        mutations = (
            lambda raw: raw.__setitem__("version", True),
            lambda raw: raw["channels"]["fah-shell-1"].__setitem__("base_ref", 123),
            lambda raw: raw["channels"]["fah-shell-1"].__setitem__(
                "native_checks", [True]
            ),
            lambda raw: raw["channels"]["fah-shell-1"].__setitem__(
                "allowed_paths", [True]
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "policy.yml"
            for mutate in mutations:
                raw = yaml.safe_load(MANIFEST.read_text(encoding="utf-8"))
                mutate(raw)
                path.write_text(yaml.safe_dump(raw), encoding="utf-8")
                with self.assertRaises(mdm.ManualDevMergeError):
                    mdm.load_policy(path)


class HappyPathTest(unittest.TestCase):
    def test_merge_pins_exact_sha_and_uses_squash(self) -> None:
        gh = FakeGH()
        result = merge(gh)
        self.assertTrue(result["merged"])
        self.assertEqual(len(gh.merge_calls), 1)
        payload = gh.merge_calls[0][1]
        self.assertEqual(payload["sha"], HEAD_SHA)
        self.assertEqual(payload["merge_method"], "squash")
        self.assertNotIn("force", payload)
        self.assertEqual(len(gh.dispatches), 1)
        self.assertEqual(gh.deletes, [])
        self.assertEqual(gh.patches, [])
        self.assertEqual(gh.labels, [])

    def test_manual_channel_dispatch_payload_has_issue_context(self) -> None:
        policy = _enabled_fixture(POLICIES["core-239"])
        gh = FakeGH(
            policy=policy,
            files=list(policy.allowed_paths or []),
            native_runs=[native_run("test")],
        )
        merge(gh, policy=policy)
        path, payload = gh.dispatches[0]
        self.assertEqual(path, "/repos/free-autonomy-harness/fah-verify/dispatches")
        self.assertEqual(
            payload,
            {
                "event_type": "meta-review",
                "client_payload": {
                    "repo": "free-autonomy-harness/fah-core",
                    "pr": 239,
                    "head_sha": HEAD_SHA,
                    "mode": "manual-channel",
                    "channel_id": "core-239",
                    "issue_repo": "free-autonomy-harness/fah-core",
                    "issue_number": 194,
                    # Свободных lease нет → lowest free = поток 1
                    # (minimax → glm), fallback — остальные по возрастанию.
                    "stream": 1,
                    "fallback_streams": "2,3,4,5,6,7,8,9,10",
                },
            },
        )

    def test_channel_without_issue_sends_empty_issue_context(self) -> None:
        policy = _enabled_fixture(POLICIES["core-233"])
        gh = FakeGH(
            policy=policy,
            files=list(policy.allowed_paths or []),
            native_runs=[native_run("test")],
        )
        result = merge(gh, policy=policy)
        self.assertTrue(result["merged"])
        client = gh.dispatches[0][1]["client_payload"]
        self.assertNotIn("issue_repo", client)
        self.assertNotIn("issue_number", client)


class IssueLessContextTest(unittest.TestCase):
    def test_issue_less_channel_requires_nonempty_title_and_body(self) -> None:
        policy = _enabled_fixture(POLICIES["core-248"])
        for kwargs in ({"title": ""}, {"body": ""}, {"title": " ", "body": " "}):
            with self.subTest(kwargs=kwargs):
                gh = FakeGH(
                    policy=policy,
                    files=list(policy.allowed_paths or []),
                    native_runs=[native_run("test")],
                    **kwargs,
                )
                with self.assertRaises(mdm.ManualDevMergeError):
                    merge(gh, policy=policy)
                self.assertEqual(gh.dispatches, [])
                self.assertEqual(gh.merge_calls, [])

    def test_issue_less_self_contained_pr_is_reviewed_without_issue(self) -> None:
        policy = _enabled_fixture(POLICIES["core-248"])
        gh = FakeGH(
            policy=policy,
            files=list(policy.allowed_paths or []),
            native_runs=[native_run("test")],
            title="test-user: rebuild request ledger from GitHub",
            body="Full task context and acceptance criteria are in this PR body.",
        )
        result = merge(gh, policy=policy)
        self.assertTrue(result["merged"])
        client = gh.dispatches[0][1]["client_payload"]
        self.assertEqual(client["channel_id"], "core-248")
        self.assertNotIn("issue_repo", client)
        self.assertNotIn("issue_number", client)

    def test_issue_backed_channel_does_not_require_pr_body(self) -> None:
        policy = _enabled_fixture(POLICIES["core-239"])
        gh = FakeGH(
            policy=policy,
            body="",
            files=list(policy.allowed_paths or []),
            native_runs=[native_run("test")],
        )
        self.assertTrue(merge(gh, policy=policy)["merged"])


class ScopeTest(unittest.TestCase):
    def test_stale_expected_sha_is_rejected_before_dispatch(self) -> None:
        gh = FakeGH()
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh, expected_head_sha="f" * 40)
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_wrong_base_or_head_ref_is_rejected(self) -> None:
        for kwargs in ({"base_ref": "dev"}, {"head_ref": "manual/other"}):
            with self.subTest(kwargs=kwargs):
                gh = FakeGH(**kwargs)
                with self.assertRaises(mdm.ManualDevMergeError):
                    merge(gh)
                self.assertEqual(gh.merge_calls, [])

    def test_fork_and_foreign_base_repo_are_rejected(self) -> None:
        for kwargs in (
            {"head_repo": "someone/fah-shell"},
            {"base_repo": "someone/fah-shell"},
        ):
            with self.subTest(kwargs=kwargs):
                gh = FakeGH(**kwargs)
                with self.assertRaises(mdm.ManualDevMergeError):
                    merge(gh)
                self.assertEqual(gh.merge_calls, [])

    def test_wrong_or_missing_pr_number_is_rejected(self) -> None:
        for kwargs in ({"pr_number": 2}, {"omit_pr_number": True}):
            with self.subTest(kwargs=kwargs):
                gh = FakeGH(**kwargs)
                with self.assertRaises(mdm.ManualDevMergeError):
                    merge(gh)
                self.assertEqual(gh.merge_calls, [])

    def test_missing_or_invalid_base_sha_is_rejected(self) -> None:
        for base_sha in ("", "not-a-sha"):
            with self.subTest(base_sha=base_sha):
                gh = FakeGH(base_sha=base_sha)
                with self.assertRaises(mdm.ManualDevMergeError):
                    merge(gh)
                self.assertEqual(gh.merge_calls, [])

    def test_closed_draft_and_dirty_pr_are_rejected(self) -> None:
        for kwargs in (
            {"state": "closed"},
            {"draft": True},
            {"mergeable_state": "dirty"},
            {"mergeable": False},
        ):
            with self.subTest(kwargs=kwargs):
                gh = FakeGH(**kwargs)
                with self.assertRaises(mdm.ManualDevMergeError):
                    merge(gh)
                self.assertEqual(gh.merge_calls, [])


class BlockedMergeableStateTest(unittest.TestCase):
    """Initial `blocked` is allowed so the merger can dispatch fresh review."""

    def test_initial_blocked_dispatches_fresh_review(self) -> None:
        gh = FakeGH(mergeable_state="blocked", mergeable_state_after_dispatch="clean")
        result = merge(gh)
        self.assertTrue(result["merged"])
        self.assertEqual(len(gh.dispatches), 1)
        self.assertEqual(gh.dispatches[0][1]["client_payload"]["head_sha"], HEAD_SHA)
        self.assertEqual(len(gh.merge_calls), 1)

    def test_final_clean_merges_exact_sha_squash_without_force(self) -> None:
        gh = FakeGH(mergeable_state="blocked", mergeable_state_after_dispatch="clean")
        merge(gh)
        self.assertEqual(len(gh.merge_calls), 1)
        _path, payload = gh.merge_calls[0]
        self.assertEqual(payload["sha"], HEAD_SHA)
        self.assertEqual(payload["merge_method"], "squash")
        self.assertNotIn("force", payload)
        self.assertNotIn("FORCE", {str(key).upper() for key in payload})
        self.assertNotIn("force", json.dumps(payload).casefold())

    def test_final_blocked_never_merges(self) -> None:
        for state in ("blocked", "dirty", "unknown"):
            with self.subTest(state=state):
                gh = FakeGH(
                    mergeable_state="blocked",
                    mergeable_state_after_dispatch=state,
                )
                with mock.patch.object(mdm.time, "sleep"):
                    with self.assertRaises(mdm.ManualDevMergeError):
                        merge(gh)
                self.assertEqual(len(gh.dispatches), 1)
                self.assertEqual(gh.merge_calls, [])

    def test_final_blocked_without_rollup_uses_honest_generic_reason(self) -> None:
        gh = FakeGH(
            mergeable_state="blocked",
            mergeable_state_after_dispatch="blocked",
        )
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            merge(gh)
        self.assertIn(
            "blocked (required checks not satisfied)", str(ctx.exception)
        )
        self.assertNotIn("statusCheckRollup:", str(ctx.exception))
        self.assertEqual(gh.merge_calls, [])

    def test_final_blocked_with_rollup_lists_only_unsatisfied_checks(self) -> None:
        gh = FakeGH(
            mergeable_state="blocked",
            mergeable_state_after_dispatch="blocked",
            status_check_rollup=[
                {
                    "__typename": "CheckRun",
                    "name": "meta-review",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                },
                {
                    "__typename": "CheckRun",
                    "name": "unit",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                },
                {"__typename": "StatusContext", "context": "test", "state": "FAILURE"},
                {
                    "__typename": "StatusContext",
                    "context": "docs",
                    "state": "SUCCESS",
                },
            ],
        )
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            merge(gh)
        reason = str(ctx.exception)
        self.assertIn("required checks not satisfied:", reason)
        self.assertIn("meta-review (COMPLETED/FAILURE)", reason)
        self.assertIn("test (FAILURE)", reason)
        self.assertNotIn("unit (", reason)
        self.assertNotIn("docs (", reason)
        self.assertEqual(gh.merge_calls, [])

    def test_final_blocked_with_all_successful_rollup_is_honest(self) -> None:
        gh = FakeGH(
            mergeable_state="blocked",
            mergeable_state_after_dispatch="blocked",
            status_check_rollup=[
                {"name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"context": "docs", "state": "SUCCESS"},
            ],
        )
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            merge(gh)
        reason = str(ctx.exception)
        self.assertIn("statusCheckRollup has no unsatisfied checks", reason)
        self.assertNotIn("required checks not satisfied:", reason)
        self.assertEqual(gh.merge_calls, [])

    def test_initial_dirty_unknown_or_unmergeable_never_dispatches(self) -> None:
        for kwargs in (
            {"mergeable_state": "dirty"},
            {"mergeable_state": "unknown"},
            {"mergeable_state": "blocked", "mergeable": False},
            {"mergeable_state": "blocked", "mergeable": None},
        ):
            with self.subTest(kwargs=kwargs):
                gh = FakeGH(**kwargs)
                with mock.patch.object(mdm.time, "sleep"):
                    with self.assertRaises(mdm.ManualDevMergeError):
                        merge(gh)
                self.assertEqual(gh.dispatches, [])
                self.assertEqual(gh.merge_calls, [])

    def test_initial_clean_still_merges(self) -> None:
        gh = FakeGH(mergeable_state="clean")
        self.assertTrue(merge(gh)["merged"])
        self.assertEqual(len(gh.merge_calls), 1)

    def test_initial_mergeable_unknown_retries_once_then_merges(self) -> None:
        gh = FakeGH(mergeable_state_sequence=["unknown", "clean"])
        with mock.patch.object(mdm.time, "sleep") as sleep:
            result = merge(gh)
        self.assertTrue(result["merged"])
        # initial read + один повтор unknown + TOCTOU-чтение перед merge
        self.assertEqual(len(gh.pull_requests), 3)
        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(result["mergeable_retries"][0]["state"], "unknown")
        self.assertEqual(len(gh.merge_calls), 1)

    def test_initial_mergeable_unknown_twice_is_retryable_without_dispatch(
        self,
    ) -> None:
        gh = FakeGH(mergeable_state_sequence=["unknown", "unknown"])
        with mock.patch.object(mdm.time, "sleep") as sleep:
            with self.assertRaises(mdm.ManualDevMergeError) as ctx:
                merge(gh)
        self.assertIn("mergeable_state=unknown", str(ctx.exception))
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(
            mdm._fallback_error_class(str(ctx.exception), http_status=None),
            "retryable",
        )

    def test_final_mergeable_unknown_retries_once_then_rejects(self) -> None:
        gh = FakeGH(mergeable_state="clean", mergeable_state_after_dispatch="unknown")
        with mock.patch.object(mdm.time, "sleep") as sleep:
            with self.assertRaises(mdm.ManualDevMergeError):
                merge(gh)
        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(gh.merge_calls, [])

    def test_missing_mergeable_state_with_null_mergeable_retries_once(self) -> None:
        gh = FakeGH(
            mergeable_state_sequence=["", "clean"],
            mergeable_sequence=[None, True],
        )
        with mock.patch.object(mdm.time, "sleep") as sleep:
            result = merge(gh)
        self.assertTrue(result["merged"])
        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(result["mergeable_retries"][0]["state"], "missing")

    def test_missing_mergeable_state_twice_is_retryable_without_dispatch(
        self,
    ) -> None:
        gh = FakeGH(mergeable_state="", mergeable=None)
        with mock.patch.object(mdm.time, "sleep") as sleep:
            with self.assertRaises(mdm.ManualDevMergeError) as ctx:
                merge(gh)
        self.assertIn("mergeability", str(ctx.exception))
        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(
            mdm._fallback_error_class(str(ctx.exception), http_status=None),
            "retryable",
        )

    def test_validate_pr_gate_depends_on_phase(self) -> None:
        gh = FakeGH(mergeable_state="blocked")
        pr = gh.get(f"/repos/{gh.policy.repository}/pulls/{gh.policy.pr}")
        self.assertEqual(
            mdm.validate_pr(pr, gh.policy, HEAD_SHA, allow_blocked=True)[0],
            HEAD_SHA,
        )
        with self.assertRaises(mdm.ManualDevMergeError):
            mdm.validate_pr(pr, gh.policy, HEAD_SHA)

        # mergeable=false stays rejected even on the initial permissive pass.
        gh = FakeGH(mergeable_state="blocked", mergeable=False)
        pr = gh.get(f"/repos/{gh.policy.repository}/pulls/{gh.policy.pr}")
        with self.assertRaises(mdm.ManualDevMergeError):
            mdm.validate_pr(pr, gh.policy, HEAD_SHA, allow_blocked=True)


class ApiRetryTest(unittest.TestCase):
    """429/rate-limit: ровно один повтор с backoff, без tight-loop."""

    def test_429_backs_off_once_then_merges(self) -> None:
        gh = FakeGH(pulls_errors=[GitHubError(429, "rate limit exceeded")])
        with mock.patch.object(mdm.time, "sleep") as sleep:
            result = merge(gh)
        self.assertTrue(result["merged"])
        # 429 + повтор, затем TOCTOU-чтение перед merge
        self.assertEqual(len(gh.pull_requests), 3)
        self.assertEqual(
            [call.args[0] for call in sleep.call_args_list],
            [mdm.DEFAULT_RETRY_BACKOFF_SECONDS],
        )
        self.assertEqual(result["api_retries"][0]["status"], 429)

    def test_429_twice_is_terminal_after_one_retry(self) -> None:
        gh = FakeGH(
            pulls_errors=[
                GitHubError(429, "rate limit"),
                GitHubError(429, "rate limit"),
            ]
        )
        with mock.patch.object(mdm.time, "sleep"):
            with self.assertRaises(GitHubError):
                merge(gh)
        self.assertEqual(len(gh.pull_requests), 2)

    def test_backoff_env_override(self) -> None:
        gh = FakeGH(pulls_errors=[GitHubError(429, "rate limit")])
        with mock.patch.dict(
            os.environ, {mdm.RETRY_BACKOFF_ENV: "0.25"}
        ), mock.patch.object(mdm.time, "sleep") as sleep:
            merge(gh)
        self.assertEqual(sleep.call_args_list[0].args[0], 0.25)

    def test_retry_after_value_wins_when_client_exposes_it(self) -> None:
        gh = FakeGH(
            pulls_errors=[
                GitHubError(429, "rate limit", retry_after=2)
            ]
        )
        with mock.patch.object(mdm.time, "sleep") as sleep:
            merge(gh)
        self.assertEqual(sleep.call_args_list[0].args[0], 2.0)

    def test_403_rate_limit_with_retry_after_backs_off(self) -> None:
        gh = FakeGH(
            pulls_errors=[
                GitHubError(
                    403, "API rate limit exceeded", retry_after=120
                )
            ]
        )
        with mock.patch.object(mdm.time, "sleep") as sleep:
            result = merge(gh)
        self.assertTrue(result["merged"])
        self.assertEqual(sleep.call_args_list[0].args[0], 120.0)
        self.assertEqual(result["api_retries"][0]["status"], 403)

    def test_retry_after_is_capped(self) -> None:
        gh = FakeGH(
            pulls_errors=[
                GitHubError(429, "rate limit", retry_after=9999)
            ]
        )
        with mock.patch.object(mdm.time, "sleep") as sleep:
            merge(gh)
        self.assertEqual(
            sleep.call_args_list[0].args[0], mdm.MAX_RETRY_BACKOFF_SECONDS
        )

    def test_parse_retry_after_seconds_and_http_date(self) -> None:
        import time as time_module
        from email.utils import formatdate

        self.assertEqual(parse_retry_after("120"), 120.0)
        self.assertIsNone(parse_retry_after(""))
        self.assertIsNone(parse_retry_after("not-a-date"))
        self.assertIsNone(parse_retry_after("-5"))
        future = formatdate(time_module.time() + 90, usegmt=True)
        parsed = parse_retry_after(future)
        self.assertIsNotNone(parsed)
        self.assertGreater(parsed, 0)
        self.assertLessEqual(parsed, 90)

    def test_403_without_rate_limit_body_is_not_retried(self) -> None:
        gh = FakeGH(
            pulls_errors=[GitHubError(403, "Resource not accessible by integration")]
        )
        with mock.patch.object(mdm.time, "sleep") as sleep:
            with self.assertRaises(GitHubError):
                merge(gh)
        self.assertEqual(sleep.call_count, 0)
        self.assertEqual(len(gh.pull_requests), 1)

    def test_backoff_env_garbage_falls_back_to_default(self) -> None:
        with mock.patch.dict(os.environ, {mdm.RETRY_BACKOFF_ENV: "not-a-number"}):
            self.assertEqual(
                mdm.retry_backoff_seconds(), mdm.DEFAULT_RETRY_BACKOFF_SECONDS
            )


class ReviewWaitBudgetTest(unittest.TestCase):
    """Per-attempt ожидание review ограничено 900s даже при большем env."""

    def test_default_and_cap_are_within_900(self) -> None:
        self.assertLessEqual(mdm.DEFAULT_REVIEW_WAIT_SECONDS, 900.0)
        self.assertLessEqual(mdm.MAX_REVIEW_WAIT_SECONDS, 900.0)

    def test_large_review_wait_is_clamped_and_visible(self) -> None:
        gh = FakeGH()
        result = mdm.merge_manual_dev_pr(
            gh,
            gh.policy,
            HEAD_SHA,
            reviewer_app_id=REVIEWER_APP_ID,
            manage_app_id=MANAGE_APP_ID,
            pause_value="false",
            review_wait_seconds=1500.0,
            poll_interval=0.001,
            lane=gh.policy.repository,
        )
        self.assertTrue(result["merged"])
        self.assertEqual(result["review_wait_seconds"], 900.0)
        self.assertEqual(result["review_wait_clamped_from"], 1500.0)


    def test_nan_review_wait_is_explicit_error(self) -> None:
        gh = FakeGH()
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            mdm.merge_manual_dev_pr(
                gh,
                gh.policy,
                HEAD_SHA,
                reviewer_app_id=REVIEWER_APP_ID,
                manage_app_id=MANAGE_APP_ID,
                pause_value="false",
                review_wait_seconds=float("nan"),
                poll_interval=0.001,
                lane=gh.policy.repository,
            )
        self.assertIn("NaN", str(ctx.exception))
        self.assertEqual(gh.pull_requests, [])


class PathPolicyTest(unittest.TestCase):
    def test_core_exact_path_set_is_required(self) -> None:
        policy = _enabled_fixture(POLICIES["core-233"])
        good = list(policy.allowed_paths or [])
        gh = FakeGH(
            policy=policy,
            files=good,
            native_runs=[native_run("test")],
        )
        self.assertTrue(merge(gh, policy=policy)["merged"])

        for files in (
            good[:-1],
            good + ["scripts/unexpected.py"],
            ["scripts/unexpected.py"],
        ):
            with self.subTest(files=files):
                gh = FakeGH(
                    policy=policy,
                    files=files,
                    native_runs=[native_run("test")],
                )
                with self.assertRaises(mdm.ManualDevMergeError):
                    merge(gh, policy=policy)
                self.assertEqual(gh.merge_calls, [])

    def test_path_scope_mismatch_reason_includes_allowed_set(self) -> None:
        policy = _enabled_fixture(POLICIES["core-233"])
        gh = FakeGH(
            policy=policy,
            files=["scripts/unexpected.py"],
            native_runs=[native_run("test")],
        )
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            merge(gh, policy=policy)
        reason = str(ctx.exception)
        self.assertIn("path scope mismatch:", reason)
        self.assertIn("extra=scripts/unexpected.py", reason)
        self.assertIn("allowed=", reason)
        for allowed in policy.allowed_paths or ():
            self.assertIn(allowed, reason)

    def test_immune_paths_are_always_rejected(self) -> None:
        # immune_review.enabled=false: прежний hard ban по immune-пути.
        for name in (
            "verify/scripts/meta_review.py",
            "manage-settings/scripts/merge.py",
            "VERIFY",
        ):
            with self.subTest(name=name):
                gh = FakeGH(files=[name])
                with mock.patch.object(
                    mdm, "_immune_review_enabled", return_value=False
                ):
                    with self.assertRaises(mdm.ManualDevMergeError):
                        merge(gh)
                self.assertEqual(gh.merge_calls, [])

    def test_rename_and_unsafe_path_are_rejected(self) -> None:
        gh = FakeGH(
            file_entries=[
                {
                    "filename": "src/new.py",
                    "previous_filename": "src/old.py",
                    "status": "renamed",
                    "patch": "@@\n+x\n",
                }
            ]
        )
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)

        gh = FakeGH(file_entries=[{"filename": "../escape.py", "status": "modified"}])
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)

    def test_changed_files_count_mismatch_is_rejected(self) -> None:
        gh = FakeGH(changed_files=99)
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)
        self.assertEqual(gh.merge_calls, [])

    def test_missing_changed_files_count_is_rejected(self) -> None:
        gh = FakeGH(omit_changed_files=True)
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)
        self.assertEqual(gh.merge_calls, [])


class MissingPatchBlobTest(unittest.TestCase):
    """Большой текстовый файл без patch: только строгий contents blob на SHA."""

    PATH = "guides/CAPABILITIES.md"

    def _gh(self, blob: bytes | None = None, **overrides: object) -> FakeGH:
        kwargs: dict = {
            "files": [self.PATH],
            "file_entries": [{"filename": self.PATH, "status": "modified"}],
        }
        if blob is not None:
            kwargs["contents_blobs"] = {self.PATH: blob}
        kwargs.update(overrides)
        return FakeGH(**kwargs)

    def test_missing_patch_with_text_blob_on_exact_sha_merges(self) -> None:
        gh = self._gh(blob=("# Capabilities\n" * 400).encode("utf-8"))
        result = merge(gh)
        self.assertTrue(result["merged"])
        self.assertEqual(result["files"], [self.PATH])
        self.assertEqual(len(gh.dispatches), 1)
        self.assertEqual(len(gh.merge_calls), 1)
        # Initial + TOCTOU проверки ходят в contents именно на exact SHA.
        self.assertEqual(len(gh.contents_requests), 2)
        for request in gh.contents_requests:
            self.assertIn(f"/contents/{self.PATH}?", request)
            self.assertIn(f"ref={HEAD_SHA}", request)

    def test_missing_patch_with_binary_blob_is_rejected(self) -> None:
        gh = self._gh(blob=b"hello\x00world\xff\xfe")
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            merge(gh)
        self.assertIn("NUL", str(ctx.exception))
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_missing_patch_with_binary_image_blob_is_allowed(self) -> None:
        # PNG/JPG и т.п. легально бинарные: GitHub не отдаёт textual patch,
        # но файл разрешён policy allowed_paths и имеет image-расширение.
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32 + b"fake"
        policy_path = "public/logo.png"
        self.PATH = policy_path
        try:
            gh = self._gh(
                blob=png,
                files=[policy_path],
                file_entries=[{"filename": policy_path, "status": "added"}],
            )
            result = merge(gh)
        finally:
            self.PATH = "guides/CAPABILITIES.md"
        self.assertTrue(result["merged"])
        self.assertEqual(result["files"], [policy_path])

    def test_missing_patch_with_non_utf8_blob_is_rejected(self) -> None:
        gh = self._gh(blob=b"\xff\xfe invalid \x80")
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            merge(gh)
        self.assertIn("UTF-8", str(ctx.exception))
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_missing_patch_with_404_blob_is_rejected(self) -> None:
        gh = self._gh()  # contents_blobs пуст: fake отвечает GitHub 404
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            merge(gh)
        self.assertIn("contents blob", str(ctx.exception))
        self.assertIn("404", str(ctx.exception))
        self.assertEqual(len(gh.contents_requests), 1)
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_missing_patch_with_oversized_blob_is_rejected(self) -> None:
        gh = self._gh(blob=b"a" * (mdm.MAX_TEXT_BLOB_BYTES + 1))
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            merge(gh)
        self.assertIn("слишком большой", str(ctx.exception))
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_missing_patch_without_fetcher_context_still_rejected(self) -> None:
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            mdm.check_file_entries(
                [{"filename": self.PATH, "status": "added"}]
            )
        self.assertIn("GitHub не отдал textual patch", str(ctx.exception))

    def test_rename_with_missing_patch_still_rejected_without_blob_fetch(self) -> None:
        gh = self._gh(
            blob=b"# text\n",
            file_entries=[
                {
                    "filename": self.PATH,
                    "previous_filename": "guides/OLD.md",
                    "status": "modified",
                }
            ],
        )
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            merge(gh)
        self.assertIn("rename/copy запрещены", str(ctx.exception))
        self.assertEqual(gh.contents_requests, [])
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_binary_patch_marker_still_rejected_without_blob_fetch(self) -> None:
        gh = self._gh(
            blob=b"# text\n",
            file_entries=[
                {
                    "filename": self.PATH,
                    "status": "modified",
                    "patch": "@@\nGIT binary patch\n",
                }
            ],
        )
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            merge(gh)
        self.assertIn("GIT binary patch", str(ctx.exception))
        self.assertEqual(gh.contents_requests, [])
        self.assertEqual(gh.merge_calls, [])

    def test_marker_text_inside_content_line_is_data_not_a_binary_patch(self) -> None:
        gh = self._gh(
            file_entries=[
                {
                    "filename": self.PATH,
                    "status": "modified",
                    "patch": '@@ -1 +1 @@\n+    "GIT binary patch"\n',
                }
            ],
        )
        self.assertTrue(merge(gh)["merged"])


class PauseTest(unittest.TestCase):
    def test_true_pause_blocks(self) -> None:
        gh = FakeGH(pause_value="true")
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)
        self.assertEqual(gh.merge_calls, [])

    def test_missing_target_variable_is_unknown_and_blocks(self) -> None:
        gh = FakeGH(pause_value=None)
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)
        self.assertEqual(gh.merge_calls, [])

    def test_target_variable_read_error_is_unknown_and_blocks(self) -> None:
        gh = FakeGH(pause_error=GitHubError(403, "Forbidden", "/variables"))
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)
        self.assertEqual(gh.merge_calls, [])

    def test_invalid_or_missing_trusted_value_blocks(self) -> None:
        gh = FakeGH()
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh, pause_value="maybe")
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh, pause_value=None)

    def test_pause_flip_after_dispatch_blocks_merge(self) -> None:
        gh = FakeGH(pause_after_dispatch="true")
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)
        self.assertEqual(gh.merge_calls, [])


class NativeCheckTest(unittest.TestCase):
    def test_missing_native_check_blocks(self) -> None:
        gh = FakeGH(native_runs=[])
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)
        self.assertEqual(gh.merge_calls, [])

    def test_failed_or_pending_native_check_blocks(self) -> None:
        for overrides in (
            {"conclusion": "failure"},
            {"status": "in_progress", "conclusion": None},
        ):
            with self.subTest(overrides=overrides):
                gh = FakeGH(native_runs=[native_run(**overrides)])
                with self.assertRaises(mdm.ManualDevMergeError):
                    merge(gh)
                self.assertEqual(gh.merge_calls, [])

    def test_native_on_other_sha_is_not_evidence(self) -> None:
        gh = FakeGH(native_runs=[native_run(head_sha=NEW_HEAD_SHA)])
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)
        self.assertEqual(gh.merge_calls, [])

    def test_reviewer_or_manager_app_cannot_provide_native_evidence(self) -> None:
        for app_id in (REVIEWER_APP_ID, MANAGE_APP_ID):
            with self.subTest(app_id=app_id):
                gh = FakeGH(native_runs=[native_run(app={"id": app_id})])
                with self.assertRaises(mdm.ManualDevMergeError):
                    merge(gh)
                self.assertEqual(gh.merge_calls, [])

    def test_missing_native_app_identity_blocks(self) -> None:
        gh = FakeGH(native_runs=[native_run(app=None)])
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)
        self.assertEqual(gh.merge_calls, [])


class ReviewTest(unittest.TestCase):
    def test_old_success_without_new_run_is_not_fresh(self) -> None:
        gh = FakeGH(
            review_runs=[review_run(id=1)],
            dispatch_creates_run=False,
        )
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)
        self.assertEqual(len(gh.dispatches), 1)
        self.assertEqual(gh.merge_calls, [])

    def test_new_run_after_old_success_is_accepted(self) -> None:
        gh = FakeGH(review_runs=[review_run(id=1)])
        result = merge(gh)
        self.assertTrue(result["merged"])
        self.assertEqual(result["baseline_review_ids"], [1])
        self.assertNotEqual(result["review_run_id"], 1)

    def test_foreign_review_app_is_not_evidence(self) -> None:
        gh = FakeGH(
            dispatched_review=review_run(app={"id": FOREIGN_APP_ID}),
        )
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)
        self.assertEqual(gh.merge_calls, [])

    def test_missing_review_is_rejected(self) -> None:
        gh = FakeGH(dispatch_creates_run=False)
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)
        self.assertEqual(gh.merge_calls, [])

    def test_failed_review_is_rejected(self) -> None:
        gh = FakeGH(dispatched_review=review_run(conclusion="failure"))
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)
        self.assertEqual(gh.merge_calls, [])

    def test_unavailable_detection_uses_output_title_and_summary(self) -> None:
        self.assertTrue(mdm._review_is_unavailable(unavailable_run()))
        self.assertTrue(
            mdm._review_is_unavailable(
                unavailable_run(
                    output={
                        "title": "meta-review",
                        "summary": "Verdict: unavailable\n\n- provider down",
                    }
                )
            )
        )
        self.assertTrue(
            mdm._review_is_unavailable(
                unavailable_run(
                    output={
                        "title": "meta-review: unavailable",
                        "summary": "- provider down",
                    }
                )
            )
        )
        self.assertFalse(mdm._review_is_unavailable(reject_run()))
        self.assertTrue(mdm._review_is_reject(reject_run()))
        self.assertFalse(mdm._review_is_unavailable(review_run()))
        # Явный reject с прозой про unavailable остаётся reject.
        self.assertFalse(
            mdm._review_is_unavailable(
                reject_run(
                    output={
                        "title": "meta-review: reject",
                        "summary": "Verdict: `reject`\n\n- evidence unavailable",
                    }
                )
            )
        )

    def test_unavailable_then_approve_merges_with_one_retry(self) -> None:
        gh = FakeGH(
            dispatched_reviews=[
                unavailable_run(id=201),
                review_run(id=202),
            ]
        )
        result = merge(gh)
        self.assertTrue(result["merged"])
        self.assertEqual(len(gh.dispatches), 2)
        self.assertEqual(result["meta_review_dispatch_count"], 2)
        self.assertEqual(result["review_retry_count"], 1)
        self.assertEqual(result["review_unavailable_run_id"], 201)
        self.assertEqual(result["review_run_id"], 202)
        self.assertEqual(len(gh.merge_calls), 1)

    def test_unavailable_twice_fails_after_exactly_one_retry(self) -> None:
        gh = FakeGH(
            dispatched_reviews=[
                unavailable_run(id=201),
                unavailable_run(id=202),
            ]
        )
        result: dict = {}
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            merge(gh, result=result)
        reason = str(ctx.exception)
        self.assertIn("verdict=unavailable", reason)
        self.assertIn("единственного повтора", reason)
        self.assertIn("check id=201", reason)
        self.assertIn("check id=202", reason)
        self.assertIn(VERIFY_DETAILS, reason)
        self.assertEqual(len(gh.dispatches), 2)
        self.assertEqual(result["review_retry_count"], 1)
        self.assertEqual(gh.merge_calls, [])

    def test_unavailable_from_summary_only_is_retried_once(self) -> None:
        gh = FakeGH(
            dispatched_reviews=[
                unavailable_run(
                    id=211,
                    output={
                        "title": "meta-review",
                        "summary": "Verdict: `unavailable`\n\n- provider down",
                    },
                ),
                review_run(id=212),
            ]
        )
        result = merge(gh)
        self.assertTrue(result["merged"])
        self.assertEqual(len(gh.dispatches), 2)

    def test_stale_head_changed_is_not_reject_and_retries_once(self) -> None:
        gh = FakeGH(dispatched_reviews=[stale_run(id=401), review_run(id=402)])
        with mock.patch.object(mdm.time, "sleep"):
            result = merge(gh)
        self.assertTrue(result["merged"])
        self.assertEqual(len(gh.dispatches), 2)
        self.assertEqual(result["meta_review_dispatch_count"], 2)
        self.assertEqual(result["review_retry_count"], 1)
        self.assertEqual(result["review_stale_run_id"], 401)
        # stale виден в JSON-отчёте даже после успешного повтора.
        self.assertEqual(result["review_class"], "approved")
        self.assertEqual(result["review_class_history"], ["stale", "approved"])
        self.assertEqual(len(gh.merge_calls), 1)

    def test_cached_stale_head_changed_does_not_block_fresh_dispatch(self) -> None:
        gh = FakeGH(review_runs=[stale_run(id=42)])
        result = merge(gh)
        self.assertTrue(result["merged"])
        self.assertEqual(len(gh.dispatches), 1)
        self.assertEqual(result["baseline_review_ids"], [42])

    def test_stale_twice_stops_after_exactly_one_retry(self) -> None:
        gh = FakeGH(dispatched_reviews=[stale_run(id=401), stale_run(id=402)])
        result: dict = {}
        with mock.patch.object(mdm.time, "sleep"):
            with self.assertRaises(mdm.ManualDevMergeError) as ctx:
                mdm.merge_manual_dev_pr(
                    gh,
                    gh.policy,
                    HEAD_SHA,
                    reviewer_app_id=REVIEWER_APP_ID,
                    manage_app_id=MANAGE_APP_ID,
                    pause_value="false",
                    review_wait_seconds=0.0,
                    poll_interval=0.001,
                    lane=gh.policy.repository,
                    result=result,
                )
        reason = str(ctx.exception)
        self.assertIn("verdict=stale", reason)
        self.assertIn("единственного повтора", reason)
        self.assertEqual(len(gh.dispatches), 2)
        self.assertEqual(result["review_class"], "stale")
        self.assertEqual(result["review_retry_count"], 1)
        self.assertEqual(gh.merge_calls, [])

    def test_stale_with_real_head_change_skips_second_dispatch(self) -> None:
        gh = FakeGH(
            dispatched_reviews=[stale_run(id=401)],
            head_after_dispatch=NEW_HEAD_SHA,
        )
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            merge(gh)
        self.assertEqual(len(gh.dispatches), 1)
        self.assertIn("head изменился", str(ctx.exception))
        self.assertEqual(gh.merge_calls, [])

    def test_content_reject_is_not_stale(self) -> None:
        self.assertFalse(mdm._review_is_stale(reject_run()))
        self.assertEqual(mdm._review_class(reject_run()), "reject")
        self.assertIsNone(mdm._review_retry_class(reject_run()))

    def test_stale_wins_over_reject_label_for_head_changed(self) -> None:
        run = reject_run(
            output={
                "title": "meta-review: reject",
                "summary": (
                    "head changed during review: verdict is not valid for "
                    "the current head"
                ),
            }
        )
        self.assertTrue(mdm._review_is_stale(run))
        self.assertFalse(mdm._review_is_reject(run))
        self.assertEqual(mdm._review_class(run), "stale")

    def test_stale_output_with_secret_does_not_leak(self) -> None:
        secret = "ghp_" + "A" * 30
        gh = FakeGH(
            dispatched_reviews=[
                stale_run(
                    id=401,
                    output={
                        "title": "meta-review: head changed",
                        "summary": "head changed during review; token " + secret,
                    },
                ),
                review_run(id=402),
            ]
        )
        with mock.patch.object(mdm.time, "sleep"):
            result = merge(gh)
        self.assertNotIn(secret, json.dumps(result))

    def test_review_fix_spec_masks_private_key_and_jwt(self) -> None:
        # Маркеры собираются в runtime: literal private-key header в added
        # line поймал бы gitleaks guard CI, а тест обязан проверять реальную
        # форму после сборки спеки.
        private_key = (
            "-----BEGIN RSA " + "PRIVATE KEY-----\n"
            "MIIEowIBAAKCAQEAsecretkeymaterial\n"
            "-----END RSA " + "PRIVATE KEY-----"
        )
        jwt = ".".join(
            (
                "eyJhbGciOiJIUzI1NiJ9",
                "eyJzdWIiOiIxMjM0NTY3ODkwIn0",
                "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
            )
        )
        run = reject_run(
            output={
                "title": "meta-review: reject",
                "summary": f"Verdict: reject\n\n{private_key}\n- jwt {jwt}",
            }
        )
        spec = mdm.build_review_fix_spec(
            TEST_POLICY,
            HEAD_SHA,
            run,
            prior_signals=0,
            secrets=[],
            base_sha="c" * 40,
        )
        self.assertEqual(spec["base_sha"], "c" * 40)
        blob = json.dumps(spec)
        self.assertNotIn("-----BEGIN", blob)
        self.assertNotIn("eyJ", blob)
        # Та же masked-форма остаётся валидной для dispatch-слоя.
        payload = mdm._review_fix_dispatch_payload(spec)
        payload_blob = json.dumps(payload)
        self.assertNotIn("-----BEGIN", payload_blob)
        self.assertNotIn("eyJ", payload_blob)

    def test_reject_is_not_retried_and_reason_names_check(self) -> None:
        gh = FakeGH(dispatched_reviews=[reject_run(id=301)])
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            merge(gh)
        reason = str(ctx.exception)
        self.assertIn("verdict=reject", reason)
        self.assertIn("check id=301", reason)
        self.assertIn(VERIFY_DETAILS, reason)
        self.assertEqual(len(gh.dispatches), 1)
        self.assertEqual(gh.merge_calls, [])

    def test_plain_failure_without_unavailable_marker_is_not_retried(self) -> None:
        gh = FakeGH(dispatched_review=review_run(conclusion="failure"))
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)
        self.assertEqual(len(gh.dispatches), 1)
        self.assertEqual(gh.merge_calls, [])

    def test_cached_reject_blocks_rerun_without_dispatch(self) -> None:
        cached_url = (
            "https://github.com/free-autonomy-harness/fah-verify/actions/runs/4242"
        )
        gh = FakeGH(
            review_runs=[
                reject_run(id=42, details_url=cached_url),
            ]
        )
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            merge(gh)
        reason = str(ctx.exception)
        self.assertIn("cached meta-review reject", reason)
        self.assertIn("check id=42", reason)
        self.assertIn(cached_url, reason)
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_cached_unavailable_does_not_block_fresh_dispatch(self) -> None:
        gh = FakeGH(review_runs=[unavailable_run(id=42)])
        result = merge(gh)
        self.assertTrue(result["merged"])
        self.assertEqual(len(gh.dispatches), 1)
        self.assertEqual(result["baseline_review_ids"], [42])

    def test_cached_success_does_not_block_fresh_dispatch(self) -> None:
        gh = FakeGH(review_runs=[review_run(id=42)])
        result = merge(gh)
        self.assertTrue(result["merged"])
        self.assertEqual(len(gh.dispatches), 1)

    def test_review_on_other_sha_is_rejected(self) -> None:
        gh = FakeGH(dispatched_review=review_run(head_sha=NEW_HEAD_SHA))
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)
        self.assertEqual(gh.merge_calls, [])

    def test_review_details_url_must_point_to_fah_verify(self) -> None:
        for url in (
            "",
            "https://evil.invalid/fah-verify/actions/runs/1",
            "https://github.com/other/repo/actions/runs/1",
            "https://github.com/free-autonomy-harness/fah-verify/actions/runs/0",
            "https://github.com/free-autonomy-harness/fah-verify/actions/runs/not-a-number",
        ):
            with self.subTest(url=url):
                gh = FakeGH(dispatched_review=review_run(details_url=url))
                with self.assertRaises(mdm.ManualDevMergeError):
                    merge(gh)
                self.assertEqual(gh.merge_calls, [])


class ReviewReuseTest(unittest.TestCase):
    """PR-M2: reuse meta-review success только по Base того же base SHA."""

    BASE = "c" * 40
    OTHER_BASE = "d" * 40

    @staticmethod
    def _stream_ids() -> list[int]:
        from review_stream_dispatch import STREAM_IDS

        return list(STREAM_IDS)

    @staticmethod
    def _lease_run(stream: int) -> dict:
        from datetime import datetime, timezone

        from review_stream_dispatch import LEASE_CHECK_NAME

        return {
            "id": 1000 + stream,
            "name": LEASE_CHECK_NAME,
            "status": "in_progress",
            "started_at": datetime.now(timezone.utc).isoformat(),
            "output": {"title": f"stream={stream}"},
        }

    @staticmethod
    def _review_with_base(
        base: str | None, *, id: int = 41, **overrides: object
    ) -> dict:
        summary = (
            "Channel: `test-channel`\n\n"
            "Verdict: `approve`\n\n"
            + (f"Base: {base}\n\n" if base else "")
            + "diff_truncated: false\n\n"
            "prompt_chars: 10\n\n"
            "model_attempts:\n- model=x attempt=1 ok=true duration_ms=1\n\n"
            "- ok"
        )
        return review_run(
            id=id,
            output={"title": "meta-review: approve", "summary": summary},
            **overrides,
        )

    def test_same_base_success_is_reused_without_dispatch(self) -> None:
        gh = FakeGH(review_runs=[self._review_with_base(self.BASE)])
        result = merge(gh)
        self.assertTrue(result["merged"])
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(result["review_reuse_reason"], "reused")
        self.assertTrue(result["review_reused"])
        self.assertEqual(result["review_reused_run_id"], 41)
        self.assertEqual(result["meta_review_dispatch_count"], 0)
        self.assertEqual(result["review_run_id"], 41)
        self.assertEqual(result["review_class"], "approved")
        self.assertEqual(len(gh.merge_calls), 1)

    def test_other_base_success_is_not_reused(self) -> None:
        gh = FakeGH(review_runs=[self._review_with_base(self.OTHER_BASE)])
        result = merge(gh)
        self.assertTrue(result["merged"])
        self.assertEqual(len(gh.dispatches), 1)
        self.assertEqual(result["review_reuse_reason"], "latest-base-mismatch")
        self.assertNotIn("review_reused", result)

    def test_missing_base_line_is_not_reused(self) -> None:
        gh = FakeGH(review_runs=[review_run(id=41)])
        result = merge(gh)
        self.assertEqual(len(gh.dispatches), 1)
        self.assertEqual(result["review_reuse_reason"], "latest-base-missing")

    def test_base_line_after_metadata_is_not_trusted(self) -> None:
        # Base в секции причин (после diff_truncated) -- недоверенный текст,
        # а не metadata-контракт: reuse запрещён.
        run = review_run(
            id=41,
            output={
                "title": "meta-review: approve",
                "summary": (
                    "Verdict: `approve`\n\n"
                    "diff_truncated: false\n\n"
                    f"Base: {self.BASE}\n"
                ),
            },
        )
        gh = FakeGH(review_runs=[run])
        result = merge(gh)
        self.assertEqual(len(gh.dispatches), 1)
        self.assertEqual(result["review_reuse_reason"], "latest-base-missing")

    def test_review_on_other_head_is_not_reused(self) -> None:
        gh = FakeGH(
            review_runs=[self._review_with_base(self.BASE, head_sha=NEW_HEAD_SHA)]
        )
        result = merge(gh)
        self.assertEqual(len(gh.dispatches), 1)
        self.assertEqual(result["review_reuse_reason"], "no-review-run")

    def test_invalid_details_url_is_not_reused(self) -> None:
        gh = FakeGH(
            review_runs=[
                self._review_with_base(
                    self.BASE, details_url="https://evil.invalid/fah-verify/actions/runs/1"
                )
            ]
        )
        result = merge(gh)
        self.assertEqual(len(gh.dispatches), 1)
        self.assertEqual(result["review_reuse_reason"], "latest-details-url-invalid")

    def test_cached_reject_wins_over_reusable_success(self) -> None:
        gh = FakeGH(
            review_runs=[self._review_with_base(self.BASE, id=41), reject_run(id=42)]
        )
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            merge(gh)
        self.assertIn("cached meta-review reject", str(ctx.exception))
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_newer_unavailable_blocks_reuse_and_keeps_retry_cap(self) -> None:
        # Более свежий failure не прячется за старым success: reuse нет,
        # единственный повтор сохраняется (cap не обходится).
        gh = FakeGH(
            review_runs=[
                self._review_with_base(self.BASE, id=41),
                unavailable_run(id=42),
            ]
        )
        result = merge(gh)
        self.assertTrue(result["merged"])
        self.assertEqual(len(gh.dispatches), 1)
        self.assertEqual(result["review_reuse_reason"], "latest-not-success")

    def test_failure_with_base_line_is_not_reused(self) -> None:
        run = unavailable_run(
            id=42,
            output={
                "title": "meta-review: reviewer unavailable",
                "summary": (
                    "Verdict: `unavailable`\n\n"
                    f"Base: {self.BASE}\n\n"
                    "diff_truncated: false\n"
                ),
            },
        )
        gh = FakeGH(review_runs=[run])
        result = merge(gh)
        self.assertTrue(result["merged"])
        self.assertEqual(len(gh.dispatches), 1)
        self.assertEqual(result["review_reuse_reason"], "latest-not-success")

    def test_reuse_holds_when_all_streams_busy(self) -> None:
        # Заняты все потоки, но валидный success уже есть: reuse не тратит
        # поток и не упирается в исчерпание.
        gh = FakeGH(
            native_runs=[native_run()]
            + [self._lease_run(sid) for sid in self._stream_ids()],
            review_runs=[self._review_with_base(self.BASE)],
        )
        result = merge(gh)
        self.assertTrue(result["merged"])
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(result["meta_review_dispatch_count"], 0)

    def test_busy_streams_pick_lowest_free(self) -> None:
        ids = self._stream_ids()
        gh = FakeGH(
            native_runs=[native_run()] + [self._lease_run(sid) for sid in ids[:3]]
        )
        merge(gh)
        payload = gh.dispatches[0][1]["client_payload"]
        self.assertEqual(payload["stream"], ids[3])
        self.assertEqual(
            payload["assumed_busy"], ",".join(str(s) for s in ids[:3])
        )

    def test_stream_exhaustion_keeps_fail_closed_without_stream_fields(self) -> None:
        gh = FakeGH(
            native_runs=[native_run()]
            + [self._lease_run(sid) for sid in self._stream_ids()],
            dispatched_reviews=[unavailable_run(id=201), unavailable_run(id=202)],
        )
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)
        self.assertEqual(len(gh.dispatches), 2)
        for _path, payload in gh.dispatches:
            self.assertNotIn("stream", payload["client_payload"])
        self.assertEqual(gh.merge_calls, [])

    def test_reuse_toctou_base_change_blocks_merge(self) -> None:
        class BaseShiftGH(FakeGH):
            def _current_base_sha(self) -> str:
                self.base_reads = getattr(self, "base_reads", 0) + 1
                if self.base_reads > 1:
                    return "e" * 40
                return super()._current_base_sha()

        gh = BaseShiftGH(review_runs=[self._review_with_base(self.BASE)])
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            merge(gh)
        self.assertIn("base SHA изменился", str(ctx.exception))
        self.assertEqual(gh.merge_calls, [])
        self.assertEqual(gh.dispatches, [])


class ToctouTest(unittest.TestCase):
    def test_head_change_after_dispatch_blocks_merge(self) -> None:
        gh = FakeGH(head_after_dispatch=NEW_HEAD_SHA)
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)
        self.assertEqual(gh.merge_calls, [])

    def test_head_change_after_dispatch_marks_stale_history(self) -> None:
        gh = FakeGH(head_after_dispatch=NEW_HEAD_SHA)
        result: dict = {}
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh, result=result)
        self.assertEqual(result["review_class"], "stale")
        self.assertIn("stale", result["review_class_history"])
        self.assertEqual(result["review_head_changed"]["actual"], NEW_HEAD_SHA)
        self.assertEqual(gh.merge_calls, [])

    def test_base_sha_change_after_dispatch_blocks_merge(self) -> None:
        gh = FakeGH(base_after_dispatch="d" * 40)
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)
        self.assertEqual(gh.merge_calls, [])

    def test_path_change_after_dispatch_blocks_merge(self) -> None:
        gh = FakeGH(files_after_dispatch=["src/main.py", "tests/test_main.py", "evil.py"])
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)
        self.assertEqual(gh.merge_calls, [])

    def test_native_failure_after_dispatch_blocks_merge(self) -> None:
        gh = FakeGH(native_after_dispatch=[native_run(conclusion="failure")])
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)
        self.assertEqual(gh.merge_calls, [])

    def test_newer_failed_review_after_dispatch_blocks_merge(self) -> None:
        gh = FakeGH(review_after_dispatch=[review_run(id=999, conclusion="failure")])
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)
        self.assertEqual(gh.merge_calls, [])


class PolicyRefTest(unittest.TestCase):
    """policy_ref: workflow/скрипт всегда из main, ветка -- только данные.

    Self-канал может читать policy-ветку, но запись канала обязана совпадать
    с main-записью; допускается только НОВЫЙ channel_id. Обычный канал с
    policy_ref != main отклоняется до любых мутаций.
    """

    def _manifest(self, tmp: str, *policies: mdm.ChannelPolicy) -> str:
        path = Path(tmp) / "main-channels.yml"
        path.write_bytes(policy_document_bytes(*policies))
        return str(path)

    def _run(
        self,
        gh: FakeGH,
        argv: list[str],
        *,
        token: str | None = "test-token",
    ) -> tuple[int, dict | None]:
        with tempfile.TemporaryDirectory() as tmp:
            out = str(Path(tmp) / "result.json")
            # lane обязателен на уровне merger'а; все PolicyRefTest-каналы
            # принадлежат repository FakeGH-политики.
            argv = argv + ["--lane", gh.policy.repository, "--out", out]
            env = {"GH_TOKEN": token} if token is not None else {}
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
                mdm, "GitHub", return_value=gh
            ), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc = mdm.main(argv)
            data = None
            if Path(out).exists():
                data = json.loads(Path(out).read_text(encoding="utf-8"))
        return rc, data

    def _argv(
        self, manifest: str, channel_id: str, policy_ref: str
    ) -> list[str]:
        return [
            "--channel-id",
            channel_id,
            "--manifest",
            manifest,
            "--expected-head-sha",
            HEAD_SHA,
            "--policy-ref",
            policy_ref,
            "--reviewer-app-id",
            str(REVIEWER_APP_ID),
            "--manage-app-id",
            str(MANAGE_APP_ID),
            "--pause-value",
            "false",
        ]

    POLICY_SHA = HEAD_SHA

    def _gh(
        self,
        policy: mdm.ChannelPolicy,
        *,
        contents: dict | None = None,
        git_refs: dict | None = None,
        git_refs_after_dispatch: dict | None = None,
    ) -> FakeGH:
        return FakeGH(
            policy=policy,
            files=list(policy.allowed_paths or ()),
            native_runs=[native_run(name) for name in policy.native_checks],
            contents_by_ref=contents,
            git_refs=(
                {"feat/policy-wave": self.POLICY_SHA}
                if git_refs is None
                else git_refs
            ),
            git_refs_after_dispatch=git_refs_after_dispatch,
        )

    def test_normalize_policy_ref_accepts_branch_forms(self) -> None:
        self.assertEqual(mdm.normalize_policy_ref(None), "main")
        self.assertEqual(mdm.normalize_policy_ref(""), "main")
        self.assertEqual(mdm.normalize_policy_ref("main"), "main")
        self.assertEqual(
            mdm.normalize_policy_ref("refs/heads/feat/policy-wave"),
            "feat/policy-wave",
        )
        self.assertEqual(
            mdm.normalize_policy_ref("  refs/heads/feat/policy-wave  "),
            "feat/policy-wave",
        )

    def test_normalize_policy_ref_rejects_unsafe_or_non_branch(self) -> None:
        for raw in (
            "refs/tags/v1.0",
            "refs/pull/1/head",
            "feat branch",
            "feat/x;echo",
            "$(whoami)",
            "-x",
            "feat/x..y",
            "feat//x",
            "feat/x/",
            "feat/x@{y}",
            "feat/x.lock",
            123,
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(mdm.ManualDevMergeError):
                    mdm.normalize_policy_ref(raw)

    def test_normalize_policy_ref_rejects_nested_refs_after_heads(self) -> None:
        # refs/heads/refs/pull/86/head раньше превращался в refs/pull/86/head
        # и проходил allowlist, читая policy с PR-head вместо ветки.
        for raw in (
            "refs/heads/refs/pull/86/head",
            "refs/heads/refs/tags/v1.0",
            "refs/heads/refs/heads/main",
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(mdm.ManualDevMergeError):
                    mdm.normalize_policy_ref(raw)

    def test_self_channel_new_channel_id_is_allowed(self) -> None:
        contents = {
            ("manual-dev-channels.yml", self.POLICY_SHA): policy_document_bytes(
                TEST_POLICY, SELF_POLICY
            )
        }
        gh = self._gh(SELF_POLICY, contents=contents)
        with tempfile.TemporaryDirectory() as tmp:
            rc, data = self._run(
                gh,
                self._argv(
                    self._manifest(tmp, TEST_POLICY),
                    SELF_POLICY.channel_id,
                    "feat/policy-wave",
                ),
            )
        self.assertEqual(rc, 0)
        self.assertTrue(data and data["merged"])
        self.assertEqual(data["policy_ref"], "feat/policy-wave")
        # SHA резолвится через git/refs API и фиксируется для аудита.
        self.assertEqual(data["policy_ref_sha"], self.POLICY_SHA)
        self.assertTrue(
            any(
                request.endswith("/git/ref/heads/feat/policy-wave")
                for request in gh.ref_requests
            ),
            gh.ref_requests,
        )
        # Policy читается через contents API по exact SHA, а не по ветке.
        self.assertTrue(gh.contents_requests)
        for request in gh.contents_requests:
            self.assertIn(f"ref={self.POLICY_SHA}", request)
        # Номер PR нового канала сверен с pulls API по head ветки.
        self.assertEqual(len(gh.pull_list_requests), 1)
        pulls_request = gh.pull_list_requests[0]
        self.assertIn("head=free-autonomy-harness%3Afeat%2Fpolicy-wave", pulls_request)
        self.assertIn("state=open", pulls_request)

    def test_new_self_channel_shape_must_be_exact(self) -> None:
        # Новая запись приходит с ветки PR: любое отличие от замороженной
        # формы (база/ветка/пути/native/repo/enabled) обязано отклоняться до
        # dispatch и merge.
        variants = (
            ("base_ref", replace(SELF_POLICY, base_ref="release")),
            ("head_ref", replace(SELF_POLICY, head_ref="feat/other")),
            (
                "repository",
                replace(SELF_POLICY, repository="free-autonomy-harness/fah-shell"),
            ),
            ("native_checks-unit", replace(SELF_POLICY, native_checks=("unit",))),
            (
                "native_checks-extra",
                replace(SELF_POLICY, native_checks=("test", "unit")),
            ),
            (
                "allowed_paths-policy-only",
                replace(
                    SELF_POLICY, allowed_paths=("manual-dev-channels.yml",)
                ),
            ),
            (
                "allowed_paths-extra",
                replace(
                    SELF_POLICY,
                    allowed_paths=(
                        "manual-dev-channels.yml",
                        "tests/test_manual_dev_merge.py",
                        "scripts/manual_dev_merge.py",
                    ),
                ),
            ),
            ("allowed_paths-null", replace(SELF_POLICY, allowed_paths=None)),
            ("enabled", replace(SELF_POLICY, enabled=False)),
        )
        for label, variant in variants:
            with self.subTest(label=label, variant=variant):
                contents = {
                    (
                        "manual-dev-channels.yml",
                        self.POLICY_SHA,
                    ): policy_document_bytes(TEST_POLICY, variant)
                }
                gh = self._gh(SELF_POLICY, contents=contents)
                with tempfile.TemporaryDirectory() as tmp:
                    rc, data = self._run(
                        gh,
                        self._argv(
                            self._manifest(tmp, TEST_POLICY),
                            variant.channel_id,
                            "feat/policy-wave",
                        ),
                    )
                self.assertEqual(rc, 1)
                self.assertFalse(data and data["merged"])
                self.assertEqual(gh.dispatches, [])
                self.assertEqual(gh.merge_calls, [])
                if label not in ("repository", "allowed_paths-null", "enabled"):
                    # Форма отклоняется до pulls API.
                    self.assertEqual(gh.pull_list_requests, [])

    def test_new_self_channel_allowed_paths_order_is_normalized(self) -> None:
        reversed_paths = replace(
            SELF_POLICY,
            allowed_paths=tuple(reversed(SELF_POLICY.allowed_paths or ())),
        )
        contents = {
            ("manual-dev-channels.yml", self.POLICY_SHA): policy_document_bytes(
                TEST_POLICY, reversed_paths
            )
        }
        gh = self._gh(SELF_POLICY, contents=contents)
        with tempfile.TemporaryDirectory() as tmp:
            rc, data = self._run(
                gh,
                self._argv(
                    self._manifest(tmp, TEST_POLICY),
                    SELF_POLICY.channel_id,
                    "feat/policy-wave",
                ),
            )
        self.assertEqual(rc, 0)
        self.assertTrue(data and data["merged"])

    def test_new_self_channel_pr_must_match_open_pr_at_head(self) -> None:
        # policy.pr -- просто число из YAML ветки; он обязан совпасть с
        # единственным открытым PR этого репо на exact head SHA.
        contents = {
            ("manual-dev-channels.yml", self.POLICY_SHA): policy_document_bytes(
                TEST_POLICY, SELF_POLICY
            )
        }

        def run_with_pr_list(
            pr_list: list[dict] | None,
        ) -> tuple[int, dict | None, FakeGH]:
            gh = self._gh(SELF_POLICY, contents=contents)
            if pr_list is not None:
                gh.pr_list = pr_list
            with tempfile.TemporaryDirectory() as tmp:
                rc, data = self._run(
                    gh,
                    self._argv(
                        self._manifest(tmp, TEST_POLICY),
                        SELF_POLICY.channel_id,
                        "feat/policy-wave",
                    ),
                )
            return rc, data, gh

        base_gh = self._gh(SELF_POLICY)
        valid_entry = base_gh._pr_payload()

        def entry(**changes: object) -> dict:
            item = json.loads(json.dumps(valid_entry))
            for dotted, value in changes.items():
                target = item
                parts = dotted.split(".")
                for part in parts[:-1]:
                    target = target[part]
                target[parts[-1]] = value
            return item

        cases = {
            "no-open-pr": ([], "не найден"),
            "closed": ([entry(state="closed")], "не найден"),
            "fork-head": (
                [entry(**{"head.repo.full_name": "someone/fork"})],
                "не найден",
            ),
            "other-base-repo": (
                [entry(**{"base.repo.full_name": "free-autonomy-harness/fah-shell"})],
                "не найден",
            ),
            "other-base-ref": ([entry(**{"base.ref": "release"})], "не найден"),
            "stale-head-sha": ([entry(**{"head.sha": NEW_HEAD_SHA})], "не найден"),
            "other-head-ref": ([entry(**{"head.ref": "feat/other"})], "не найден"),
            "ambiguous": (
                [entry(number=999), entry(number=1000)],
                "неоднозначный",
            ),
        }
        for label, (pr_list, reason_part) in cases.items():
            with self.subTest(label=label):
                rc, data, gh = run_with_pr_list(pr_list)
                self.assertEqual(rc, 1)
                self.assertFalse(data and data["merged"])
                self.assertIn(reason_part, data["reason"])
                self.assertEqual(gh.dispatches, [])
                self.assertEqual(gh.merge_calls, [])

        # Номер в записи не совпадает с реальным открытым PR -- отказ.
        wrong_number = replace(SELF_POLICY, pr=SELF_POLICY.pr + 1)
        contents[("manual-dev-channels.yml", self.POLICY_SHA)] = (
            policy_document_bytes(TEST_POLICY, wrong_number)
        )
        rc, data, gh = run_with_pr_list(None)
        self.assertEqual(rc, 1)
        self.assertFalse(data and data["merged"])
        self.assertIn("не совпадает", data["reason"])
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_self_channel_matching_record_is_allowed(self) -> None:
        contents = {
            ("manual-dev-channels.yml", self.POLICY_SHA): policy_document_bytes(
                SELF_POLICY
            )
        }
        gh = self._gh(SELF_POLICY, contents=contents)
        with tempfile.TemporaryDirectory() as tmp:
            rc, data = self._run(
                gh,
                self._argv(
                    self._manifest(tmp, SELF_POLICY),
                    SELF_POLICY.channel_id,
                    "refs/heads/feat/policy-wave",
                ),
            )
        self.assertEqual(rc, 0)
        self.assertTrue(data and data["merged"])
        self.assertEqual(data["policy_ref_sha"], self.POLICY_SHA)
        # self-канал: policy_ref == head_ref PR, поэтому SHA ветки == head PR.
        self.assertEqual(data["policy_ref_sha"], HEAD_SHA)
        # Перед merge ref перечитан и снова совпал с head.
        self.assertEqual(data["policy_ref_sha_recheck"], HEAD_SHA)

    def test_policy_ref_sha_must_equal_pr_head(self) -> None:
        # force-push: policy-ветка ушла с head PR на другой коммит.  Policy,
        # прочитанная с этого коммита, не может авторизовать merge head
        # (TOCTOU): отказ обязан случиться до dispatch meta-review и merge.
        stale_sha = "8" * 40
        contents = {
            ("manual-dev-channels.yml", stale_sha): policy_document_bytes(
                SELF_POLICY
            )
        }
        gh = self._gh(
            SELF_POLICY,
            contents=contents,
            git_refs={"feat/policy-wave": stale_sha},
        )
        with tempfile.TemporaryDirectory() as tmp:
            rc, data = self._run(
                gh,
                self._argv(
                    self._manifest(tmp, SELF_POLICY),
                    SELF_POLICY.channel_id,
                    "feat/policy-wave",
                ),
            )
        self.assertEqual(rc, 1)
        self.assertFalse(data and data["merged"])
        self.assertIn("head PR", data["reason"])
        # SHA зафиксирован в структурированном результате, а не только в reason.
        self.assertEqual(data["policy_ref_sha"], stale_sha)
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_policy_ref_moving_after_dispatch_blocks_merge(self) -> None:
        # Между чтением policy и merge-вызовом ветку force-push'нули: повторная
        # сверка git/ref прямо перед merge обязана поймать это и не мержить.
        moved_sha = "7" * 40
        contents = {
            ("manual-dev-channels.yml", self.POLICY_SHA): policy_document_bytes(
                SELF_POLICY
            )
        }
        gh = self._gh(
            SELF_POLICY,
            contents=contents,
            git_refs={"feat/policy-wave": self.POLICY_SHA},
            git_refs_after_dispatch={"feat/policy-wave": moved_sha},
        )
        with tempfile.TemporaryDirectory() as tmp:
            rc, data = self._run(
                gh,
                self._argv(
                    self._manifest(tmp, SELF_POLICY),
                    SELF_POLICY.channel_id,
                    "feat/policy-wave",
                ),
            )
        self.assertEqual(rc, 1)
        self.assertFalse(data and data["merged"])
        self.assertIn("перед merge", data["reason"])
        self.assertIn(moved_sha, data["reason"])
        self.assertEqual(data["policy_ref_sha"], self.POLICY_SHA)
        self.assertEqual(len(gh.dispatches), 1)
        self.assertEqual(gh.merge_calls, [])

    def test_new_self_channel_requires_policy_ref_equal_head_ref(self) -> None:
        contents = {
            ("manual-dev-channels.yml", self.POLICY_SHA): policy_document_bytes(
                TEST_POLICY, SELF_POLICY
            )
        }
        gh = self._gh(
            SELF_POLICY,
            contents=contents,
            git_refs={"feat/other-policy-branch": self.POLICY_SHA},
        )
        with tempfile.TemporaryDirectory() as tmp:
            rc, data = self._run(
                gh,
                self._argv(
                    self._manifest(tmp, TEST_POLICY),
                    SELF_POLICY.channel_id,
                    # SELF_POLICY.head_ref -- feat/policy-wave
                    "feat/other-policy-branch",
                ),
            )
        self.assertEqual(rc, 1)
        self.assertFalse(data and data["merged"])
        self.assertIn("head_ref", data["reason"])
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def _extra_channel(self) -> mdm.ChannelPolicy:
        # Обычный новый канал волны (как fah-core-362 в policy-волне #112):
        # он не dispatched, просто присутствует в policy-документе на ветке.
        return mdm.ChannelPolicy(
            channel_id="fah-core-1000",
            enabled=True,
            repository="free-autonomy-harness/fah-core",
            base_ref="main",
            head_ref="test/extra-wave",
            pr=1000,
            native_checks=("test",),
            issue=None,
            issue_repo=None,
            allowed_paths=("tests/test_extra.py",),
        )

    def test_extra_new_channel_is_rejected_when_pr_does_not_change_policy(self) -> None:
        # Extra-канал в policy_ref легитимен только как часть диффа самого
        # мерджащегося PR: если PR не меняет policy-файл, ветка -- чужие данные.
        extra = self._extra_channel()
        contents = {
            ("manual-dev-channels.yml", self.POLICY_SHA): policy_document_bytes(
                TEST_POLICY, SELF_POLICY, extra
            )
        }
        gh = self._gh(SELF_POLICY, contents=contents)
        gh.files = ["src/main.py"]
        with tempfile.TemporaryDirectory() as tmp:
            rc, data = self._run(
                gh,
                self._argv(
                    self._manifest(tmp, TEST_POLICY),
                    SELF_POLICY.channel_id,
                    "feat/policy-wave",
                ),
            )
        self.assertEqual(rc, 1)
        self.assertFalse(data and data["merged"])
        self.assertIn(extra.channel_id, data["reason"])
        self.assertIn("не меняет", data["reason"])
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_extra_new_channels_allowed_when_policy_ref_is_pr_head(self) -> None:
        # Policy-волна: несколько новых каналов одним PR.  policy_ref == head
        # этого PR, и PR меняет policy-файл -- extra-каналы входят в его дифф
        # и после merge станут обычной main-политикой.
        extra = self._extra_channel()
        contents = {
            ("manual-dev-channels.yml", self.POLICY_SHA): policy_document_bytes(
                TEST_POLICY, SELF_POLICY, extra
            )
        }
        gh = self._gh(SELF_POLICY, contents=contents)
        with tempfile.TemporaryDirectory() as tmp:
            rc, data = self._run(
                gh,
                self._argv(
                    self._manifest(tmp, TEST_POLICY),
                    SELF_POLICY.channel_id,
                    "feat/policy-wave",
                ),
            )
        self.assertEqual(rc, 0)
        self.assertTrue(data and data["merged"])
        self.assertEqual(len(gh.merge_calls), 1)

    def test_extra_new_channel_rejected_when_policy_ref_is_not_pr_head(self) -> None:
        # policy_ref сдвинут с head PR (force-push/чужая ветка): extra-каналы
        # с такой ветки не могут авторизовать merge.
        stale_sha = "8" * 40
        extra = self._extra_channel()
        contents = {
            ("manual-dev-channels.yml", stale_sha): policy_document_bytes(
                TEST_POLICY, SELF_POLICY, extra
            )
        }
        gh = self._gh(
            SELF_POLICY,
            contents=contents,
            git_refs={"feat/policy-wave": stale_sha},
        )
        with tempfile.TemporaryDirectory() as tmp:
            rc, data = self._run(
                gh,
                self._argv(
                    # SELF_POLICY уже в main: сначала проверяется именно
                    # extra-канал/пин, а не форма нового self-канала.
                    self._manifest(tmp, TEST_POLICY, SELF_POLICY),
                    SELF_POLICY.channel_id,
                    "feat/policy-wave",
                ),
            )
        self.assertEqual(rc, 1)
        self.assertFalse(data and data["merged"])
        self.assertIn(extra.channel_id, data["reason"])
        self.assertIn("не совпадает с head PR", data["reason"])
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_self_channel_changed_record_is_rejected_before_mutations(self) -> None:
        variants = (
            replace(
                SELF_POLICY,
                allowed_paths=(
                    "manual-dev-channels.yml",
                    "scripts/manual_dev_merge.py",
                ),
            ),
            replace(SELF_POLICY, native_checks=("test", "unit")),
            replace(SELF_POLICY, head_ref="feat/other"),
            replace(SELF_POLICY, pr=1000),
            replace(SELF_POLICY, enabled=False),
        )
        for variant in variants:
            with self.subTest(variant=variant):
                contents = {
                    (
                        "manual-dev-channels.yml",
                        self.POLICY_SHA,
                    ): policy_document_bytes(variant)
                }
                gh = self._gh(SELF_POLICY, contents=contents)
                with tempfile.TemporaryDirectory() as tmp:
                    rc, data = self._run(
                        gh,
                        self._argv(
                            self._manifest(tmp, SELF_POLICY),
                            SELF_POLICY.channel_id,
                            "feat/policy-wave",
                        ),
                    )
                self.assertEqual(rc, 1)
                self.assertFalse(data and data["merged"])
                self.assertEqual(gh.dispatches, [])
                self.assertEqual(gh.merge_calls, [])

    def _wave_policy(
        self, *, enabled: bool = True, channel_id: str = "fah-shell-777"
    ) -> mdm.ChannelPolicy:
        # Обычный (не self) audit-канал policy-волны: его PR уже мёртв.
        return mdm.ChannelPolicy(
            channel_id=channel_id,
            enabled=enabled,
            repository="free-autonomy-harness/fah-shell",
            base_ref="main",
            head_ref="manual/dead-channel",
            pr=777,
            native_checks=("unit",),
            issue=None,
            issue_repo=None,
            allowed_paths=None,
        )

    MERGE_BASE_SHA = "e" * 40

    def _run_policy_wave(
        self,
        main_policies: list[mdm.ChannelPolicy],
        ref_policies: list[mdm.ChannelPolicy],
        *,
        pull_states: dict[int, dict] | None = None,
        pulls_errors: list[BaseException | None] | None = None,
        merge_base_policies: list[mdm.ChannelPolicy] | None = None,
        merge_base_sha: str | None = None,
        files: list[str] | None = None,
    ) -> tuple[int, dict | None, FakeGH]:
        contents = {
            ("manual-dev-channels.yml", self.POLICY_SHA): policy_document_bytes(
                *ref_policies
            ),
            (
                "manual-dev-channels.yml",
                merge_base_sha or self.MERGE_BASE_SHA,
            ): policy_document_bytes(
                *(
                    main_policies
                    if merge_base_policies is None
                    else merge_base_policies
                )
            ),
        }
        gh = self._gh(SELF_POLICY, contents=contents)
        if merge_base_sha is not None:
            gh.merge_base_sha = merge_base_sha
        if files is not None:
            gh.files = list(files)
        gh.pull_states.update(
            {
                int(number): dict(payload)
                for number, payload in (pull_states or {}).items()
            }
        )
        if pulls_errors is not None:
            gh.pulls_errors = list(pulls_errors)
        with tempfile.TemporaryDirectory() as tmp:
            rc, data = self._run(
                gh,
                self._argv(
                    self._manifest(tmp, *main_policies),
                    SELF_POLICY.channel_id,
                    "feat/policy-wave",
                ),
            )
        return rc, data, gh

    def test_policy_wave_may_disable_channel_whose_pr_merged(self) -> None:
        # Находка #117: policy-волна штатно отключает каналы, чьи PR уже
        # merged.  Единственный diff -- enabled true→false, live PR мёртв.
        dead = self._wave_policy()
        rc, data, gh = self._run_policy_wave(
            [dead, SELF_POLICY],
            [replace(dead, enabled=False), SELF_POLICY],
            pull_states={
                dead.pr: {
                    "state": "closed",
                    "merged": True,
                    "merged_at": "2026-12-20T00:00:00Z",
                }
            },
        )
        self.assertEqual(rc, 0, data and data.get("reason"))
        self.assertTrue(data and data["merged"])
        self.assertTrue(
            any(
                request.endswith(f"/pulls/{dead.pr}")
                for request in gh.pull_requests
            ),
            gh.pull_requests,
        )

    def test_policy_wave_may_disable_channel_whose_pr_closed_unmerged(self) -> None:
        # Closed без merge -- тоже мёртвый канал (ничего не смержит).
        dead = self._wave_policy()
        rc, data, gh = self._run_policy_wave(
            [dead, SELF_POLICY],
            [replace(dead, enabled=False), SELF_POLICY],
            pull_states={
                dead.pr: {"state": "closed", "merged": False, "merged_at": None}
            },
        )
        self.assertEqual(rc, 0, data and data.get("reason"))
        self.assertTrue(data and data["merged"])

    def test_policy_wave_cannot_disable_channel_whose_pr_open(self) -> None:
        # Живой PR: отключать канал нельзя, даже если прочие поля совпадают.
        dead = self._wave_policy()
        rc, data, gh = self._run_policy_wave(
            [dead, SELF_POLICY],
            [replace(dead, enabled=False), SELF_POLICY],
            pull_states={dead.pr: {"state": "open"}},
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data and data["merged"])
        self.assertIn("ещё открыт", data["reason"])
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_policy_wave_cannot_enable_disabled_channel(self) -> None:
        # Обратный переход (false→true) -- не ослабление: даже мёртвый PR
        # не даёт включить канал обратно.
        dead = self._wave_policy(enabled=False)
        rc, data, gh = self._run_policy_wave(
            [dead, SELF_POLICY],
            [self._wave_policy(enabled=True), SELF_POLICY],
            pull_states={dead.pr: {"state": "closed", "merged": True}},
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data and data["merged"])
        self.assertIn("enabled: main=False, policy_ref=True", data["reason"])
        # Включение отвергается по diff, live PR не читается.
        self.assertEqual(gh.pull_requests, [])
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_policy_wave_cannot_disable_and_change_other_fields(self) -> None:
        # enabled true→false допустим только как ЕДИНСТВЕННЫЙ diff.
        dead = self._wave_policy()
        rc, data, gh = self._run_policy_wave(
            [dead, SELF_POLICY],
            [replace(dead, enabled=False, head_ref="manual/other"), SELF_POLICY],
            pull_states={dead.pr: {"state": "closed", "merged": True}},
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data and data["merged"])
        self.assertIn("head_ref", data["reason"])
        self.assertEqual(gh.pull_requests, [])
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_policy_wave_channel_missing_from_ref_is_rejected(self) -> None:
        # Канал существовал на merge-base, но ветка его удалила -> отказ.
        dead = self._wave_policy()
        rc, data, gh = self._run_policy_wave([dead, SELF_POLICY], [SELF_POLICY])
        self.assertEqual(rc, 1)
        self.assertFalse(data and data["merged"])
        self.assertIn("отсутствует в policy_ref", data["reason"])
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])
        # merge-base ветки и main прочитан через compare API.
        self.assertEqual(len(gh.compare_requests), 1)
        self.assertIn(f"main...{self.POLICY_SHA}", gh.compare_requests[0])

    def test_policy_ref_older_base_missing_new_main_channel_is_allowed(self) -> None:
        # Audit #639 p.5: канал добавлен в main ПОСЛЕ ответвления policy_ref
        # (на merge-base его не было).  Ветка его не трогала -> не проблема,
        # merge разрешён, main-запись 3-way merge сохранит.
        new_in_main = self._wave_policy(channel_id="fah-shell-778")
        rc, data, gh = self._run_policy_wave(
            [new_in_main, SELF_POLICY],
            [SELF_POLICY],
            merge_base_policies=[SELF_POLICY],
        )
        self.assertEqual(rc, 0, data and data.get("reason"))
        self.assertTrue(data and data["merged"])
        self.assertEqual(len(gh.merge_calls), 1)
        # Канал из merge-base, но пропавший в ветке, всё равно отвергается.
        old_channel = self._wave_policy()
        rc, data, gh = self._run_policy_wave(
            [old_channel, new_in_main, SELF_POLICY],
            [SELF_POLICY],
            merge_base_policies=[old_channel, SELF_POLICY],
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data and data["merged"])
        self.assertIn(f"{old_channel.channel_id}: отсутствует", data["reason"])
        self.assertNotIn(new_in_main.channel_id, data["reason"])
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_policy_ref_older_base_self_channel_only_is_allowed(self) -> None:
        # Старый base политики меняет только self-канал: новая self-запись
        # проходит строгую форму/PR-пин, новый main-канал не требуется.
        new_in_main = self._wave_policy(channel_id="fah-shell-778")
        rc, data, gh = self._run_policy_wave(
            [TEST_POLICY, new_in_main],
            [TEST_POLICY, SELF_POLICY],
            merge_base_policies=[TEST_POLICY],
        )
        self.assertEqual(rc, 0, data and data.get("reason"))
        self.assertTrue(data and data["merged"])
        self.assertEqual(len(gh.merge_calls), 1)

    def test_policy_ref_older_base_cannot_add_nonself_channel(self) -> None:
        # Ослабление не расширяется: новый не-self канал на ветке (даже при
        # старом merge-base) по-прежнему отвергается extra-проверкой, если
        # PR не меняет policy-файл.
        new_in_main = self._wave_policy(channel_id="fah-shell-778")
        extra = self._extra_channel()
        rc, data, gh = self._run_policy_wave(
            [new_in_main, SELF_POLICY],
            [SELF_POLICY, extra],
            merge_base_policies=[SELF_POLICY],
            files=["src/main.py"],
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data and data["merged"])
        self.assertIn(extra.channel_id, data["reason"])
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_policy_ref_older_base_unreadable_merge_base_is_rejected(self) -> None:
        # Нет merge-base (compare API 404) -> fail-closed, отсутствие канала
        # в ветке не прощается.
        new_in_main = self._wave_policy(channel_id="fah-shell-778")
        rc, data, gh = self._run_policy_wave(
            [new_in_main, SELF_POLICY],
            [SELF_POLICY],
            merge_base_policies=[SELF_POLICY],
            merge_base_sha="missing-base",
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data and data["merged"])
        self.assertIn("merge-base", data["reason"])
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_policy_ref_divergence_dispatches_signal_with_known_coords(self) -> None:
        # Сбой ДО резолва PR: policy_ref разошёлся с main.  Координаты сигнала
        # берутся из подтверждённого контекста merger'а (lane канала +
        # однозначный channel_id + expected_head_sha), поэтому merge-failure
        # dispatch идёт, а не теряется вместе с неразрешённым PR.
        dead = self._wave_policy()
        contents = {
            ("manual-dev-channels.yml", self.POLICY_SHA): policy_document_bytes(
                replace(dead, head_ref="manual/other"), SELF_POLICY
            )
        }
        gh = self._gh(SELF_POLICY, contents=contents)
        with tempfile.TemporaryDirectory() as tmp:
            rc, data = self._run(
                gh,
                self._argv(
                    self._manifest(tmp, dead, SELF_POLICY),
                    SELF_POLICY.channel_id,
                    "feat/policy-wave",
                ),
            )
        self.assertEqual(rc, 1)
        self.assertIn("расходится с main", data["reason"])
        # Merge-гейт не изменился: ни review-dispatch, ни merge не было.
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])
        self.assertEqual(len(gh.core_dispatches), 1)
        _path, payload = gh.core_dispatches[0]
        self.assertEqual(payload["event_type"], "merge-failure")
        coords = payload["client_payload"]
        self.assertEqual(coords["repo"], SELF_POLICY.repository)
        self.assertEqual(coords["pr"], SELF_POLICY.pr)
        self.assertEqual(coords["head_sha"], HEAD_SHA)

    def test_unknown_channel_with_ambiguous_id_skips_signal_dispatch(self) -> None:
        # Неизвестный канал с неоднозначным id: PR-номер не угадывается,
        # сигнал без координат не отправляется -- прежний skip.
        gh = self._gh(SELF_POLICY)
        with tempfile.TemporaryDirectory() as tmp:
            rc, data = self._run(
                gh,
                self._argv(
                    self._manifest(tmp, SELF_POLICY),
                    "core-docs-277",
                    "main",
                ),
            )
        self.assertEqual(rc, 1)
        self.assertIn("unknown channel_id", data["reason"])
        self.assertEqual(gh.core_dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_policy_wave_disable_with_unreadable_pr_is_rejected(self) -> None:
        # Live GET PR не удался -- fail-closed, как раньше.
        dead = self._wave_policy()
        rc, data, gh = self._run_policy_wave(
            [dead, SELF_POLICY],
            [replace(dead, enabled=False), SELF_POLICY],
            pulls_errors=[GitHubError(500, "boom", f"/pulls/{dead.pr}")],
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data and data["merged"])
        self.assertIn("не читается", data["reason"])
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_policy_wave_disable_with_unexpected_pr_state_is_rejected(self) -> None:
        dead = self._wave_policy()
        rc, data, gh = self._run_policy_wave(
            [dead, SELF_POLICY],
            [replace(dead, enabled=False), SELF_POLICY],
            pull_states={dead.pr: {"state": "weird"}},
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data and data["merged"])
        self.assertIn("неожиданный state", data["reason"])
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_ordinary_channel_requires_main_policy_ref(self) -> None:
        other_sha = "8" * 40
        contents = {
            ("manual-dev-channels.yml", other_sha): policy_document_bytes(
                TEST_POLICY
            )
        }
        gh = self._gh(
            TEST_POLICY, contents=contents, git_refs={"feat/other": other_sha}
        )
        with tempfile.TemporaryDirectory() as tmp:
            rc, data = self._run(
                gh,
                self._argv(
                    self._manifest(tmp, TEST_POLICY),
                    TEST_POLICY.channel_id,
                    "feat/other",
                ),
            )
        self.assertEqual(rc, 1)
        self.assertFalse(data and data["merged"])
        self.assertIn("разрешён только для self-канала", data["reason"])
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_unreadable_policy_ref_is_rejected(self) -> None:
        gh = self._gh(SELF_POLICY, git_refs={})
        with tempfile.TemporaryDirectory() as tmp:
            rc, data = self._run(
                gh,
                self._argv(
                    self._manifest(tmp, TEST_POLICY),
                    SELF_POLICY.channel_id,
                    "feat/policy-wave",
                ),
            )
        self.assertEqual(rc, 1)
        self.assertFalse(data and data["merged"])
        self.assertIn("не найден", data["reason"])
        # Несуществующий ref отклоняется ДО чтения contents.
        self.assertEqual(gh.contents_requests, [])
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])


class LaneTest(unittest.TestCase):
    """Один repository = одна полоса merger'а; чужая полоса -- fail-closed."""

    def setUp(self) -> None:
        self.policy = TEST_POLICY

    def test_empty_lane_is_rejected(self) -> None:
        # YAML-контракт workflow делает lane required, а merger дополнительно
        # отклоняет пустой lane: иначе он попал бы в отдельную 'default'-полосу.
        for lane in ("", "   "):
            with self.subTest(lane=lane):
                with self.assertRaises(mdm.ManualDevMergeError) as ctx:
                    mdm.validate_lane(lane, self.policy)
                self.assertIn("lane", str(ctx.exception))

    def test_own_repository_lane_is_accepted(self) -> None:
        self.assertEqual(
            mdm.validate_lane(self.policy.repository, self.policy),
            self.policy.repository,
        )

    def test_lane_returns_canonical_policy_repository(self) -> None:
        # Concurrency group workflow строится из сырого inputs.lane, поэтому
        # merger не нормализует регистр: канонический repository проходит
        # как есть, а 'Owner/Repo' -- уже другая полоса и отклоняется.
        self.assertEqual(
            mdm.validate_lane(self.policy.repository, self.policy),
            self.policy.repository,
        )
        with self.assertRaises(mdm.ManualDevMergeError):
            mdm.validate_lane(self.policy.repository.upper(), self.policy)

    def test_case_variant_lane_is_rejected(self) -> None:
        owner, repo = self.policy.repository.split("/")
        for lane in (
            f"{owner.upper()}/{repo}",
            f"{owner}/{repo.upper()}",
            f"{owner.capitalize()}/{repo.capitalize()}",
        ):
            with self.subTest(lane=lane):
                with self.assertRaises(mdm.ManualDevMergeError) as ctx:
                    mdm.validate_lane(lane, self.policy)
                self.assertIn("lane", str(ctx.exception))

    def test_alias_forms_are_rejected(self) -> None:
        owner, repo = self.policy.repository.split("/")
        for lane in (
            f"{owner}//{repo}/",
            f"{owner}/{repo}/",
            f"/{owner}/{repo}",
            f"{owner}//{repo}",
            f"{owner}/{repo}//",
            f" {owner}/{repo}",
        ):
            with self.subTest(lane=lane):
                with self.assertRaises(mdm.ManualDevMergeError) as ctx:
                    mdm.validate_lane(lane, self.policy)
                self.assertIn("lane", str(ctx.exception))

    def test_foreign_repository_lane_is_rejected(self) -> None:
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            mdm.validate_lane("free-autonomy-harness/fah-core", self.policy)
        self.assertIn("не совпадает с repository", str(ctx.exception))

    def test_special_characters_are_rejected(self) -> None:
        for lane in (
            "free-autonomy-harness/fah-shell lane",
            "free-autonomy-harness/fah-shell;echo",
            "free-autonomy-harness/fah-shell${{x}}",
            "free-autonomy-harness/fah\nshell",
        ):
            with self.subTest(lane=lane):
                with self.assertRaises(mdm.ManualDevMergeError):
                    mdm.validate_lane(lane, self.policy)

    def test_merge_rejects_foreign_lane_before_any_github_call(self) -> None:
        gh = FakeGH(policy=self.policy)
        with self.assertRaises(mdm.ManualDevMergeError):
            mdm.merge_manual_dev_pr(
                gh,
                self.policy,
                HEAD_SHA,
                reviewer_app_id=REVIEWER_APP_ID,
                manage_app_id=MANAGE_APP_ID,
                pause_value="false",
                lane="free-autonomy-harness/fah-core",
            )
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])


class MainTest(unittest.TestCase):
    def _single_channel_manifest(self, tmp: str, policy: mdm.ChannelPolicy) -> str:
        """Enabled one-channel manifest so main() wiring tests don't depend on
        a frozen manifest channel staying enabled."""
        path = Path(tmp) / "channels.yml"
        path.write_text(
            yaml.safe_dump(
                {
                    "version": 1,
                    "owner": "free-autonomy-harness",
                    "channels": {
                        policy.channel_id: {
                            "enabled": True,
                            "repository": policy.repository,
                            "base_ref": policy.base_ref,
                            "head_ref": policy.head_ref,
                            "pr": policy.pr,
                            "native_checks": list(policy.native_checks),
                            "issue": policy.issue,
                            "issue_repo": policy.issue_repo,
                            "allowed_paths": list(policy.allowed_paths or ()),
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        return str(path)

    def _run(
        self,
        gh: FakeGH,
        argv: list[str],
        *,
        token: str | None = "test-token",
    ) -> tuple[int, dict | None]:
        with tempfile.TemporaryDirectory() as tmp:
            out = str(Path(tmp) / "result.json")
            argv = argv + ["--out", out]
            env = {"GH_TOKEN": token} if token is not None else {}
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
                mdm, "GitHub", return_value=gh
            ), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc = mdm.main(argv)
            data = None
            if Path(out).exists():
                data = json.loads(Path(out).read_text(encoding="utf-8"))
        return rc, data

    def test_main_happy_path(self) -> None:
        policy = _enabled_fixture(POLICIES["core-233"])
        gh = FakeGH(
            policy=policy,
            files=list(policy.allowed_paths or ()),
            native_runs=[native_run("test")],
        )
        with tempfile.TemporaryDirectory() as tmp:
            rc, data = self._run(
                gh,
                [
                    "--channel-id", "core-233",
                    "--manifest", self._single_channel_manifest(tmp, policy),
                    "--expected-head-sha", HEAD_SHA,
                    "--reviewer-app-id", str(REVIEWER_APP_ID),
                    "--manage-app-id", str(MANAGE_APP_ID),
                    "--pause-value", "false",
                    "--lane", policy.repository,
                ],
            )
        self.assertEqual(rc, 0)
        self.assertTrue(data and data["merged"])
        self.assertEqual(data["lane"], policy.repository)

    def test_main_missing_lane_is_rejected_before_mutations(self) -> None:
        policy = _enabled_fixture(POLICIES["core-233"])
        gh = FakeGH(
            policy=policy,
            files=list(policy.allowed_paths or ()),
            native_runs=[native_run("test")],
        )
        with tempfile.TemporaryDirectory() as tmp:
            rc, data = self._run(
                gh,
                [
                    "--channel-id", "core-233",
                    "--manifest", self._single_channel_manifest(tmp, policy),
                    "--expected-head-sha", HEAD_SHA,
                    "--reviewer-app-id", str(REVIEWER_APP_ID),
                    "--manage-app-id", str(MANAGE_APP_ID),
                    "--pause-value", "false",
                ],
            )
        self.assertEqual(rc, 1)
        self.assertFalse(data and data["merged"])
        self.assertIn("lane", data["reason"])
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_main_foreign_lane_is_rejected_before_mutations(self) -> None:
        policy = _enabled_fixture(POLICIES["core-233"])
        gh = FakeGH(
            policy=policy,
            files=list(policy.allowed_paths or ()),
            native_runs=[native_run("test")],
        )
        with tempfile.TemporaryDirectory() as tmp:
            rc, data = self._run(
                gh,
                [
                    "--channel-id", "core-233",
                    "--manifest", self._single_channel_manifest(tmp, policy),
                    "--expected-head-sha", HEAD_SHA,
                    "--reviewer-app-id", str(REVIEWER_APP_ID),
                    "--manage-app-id", str(MANAGE_APP_ID),
                    "--pause-value", "false",
                    "--lane", "free-autonomy-harness/fah-shell",
                ],
            )
        self.assertEqual(rc, 1)
        self.assertFalse(data and data["merged"])
        self.assertIn("lane", data["reason"])
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_main_rejects_non_exact_sha_with_whitespace(self) -> None:
        policy = _enabled_fixture(POLICIES["core-233"])
        with tempfile.TemporaryDirectory() as tmp:
            rc, data = self._run(
                FakeGH(
                    policy=policy,
                    files=list(policy.allowed_paths or ()),
                    native_runs=[native_run("test")],
                ),
                [
                    "--channel-id", "core-233",
                    "--manifest", self._single_channel_manifest(tmp, policy),
                    "--expected-head-sha", f" {HEAD_SHA} ",
                    "--reviewer-app-id", str(REVIEWER_APP_ID),
                    "--manage-app-id", str(MANAGE_APP_ID),
                    "--pause-value", "false",
                    "--lane", policy.repository,
                ],
            )
        self.assertEqual(rc, 1)
        self.assertFalse(data and data["merged"])
        self.assertEqual(data and data.get("head_sha"), "")

    def test_main_rejects_unknown_channel(self) -> None:
        rc, data = self._run(
            FakeGH(),
            [
                "--channel-id", "unknown",
                "--expected-head-sha", HEAD_SHA,
                "--reviewer-app-id", str(REVIEWER_APP_ID),
                "--manage-app-id", str(MANAGE_APP_ID),
                "--pause-value", "false",
            ],
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data and data["merged"])

    def test_main_rejects_same_app_ids(self) -> None:
        rc, _data = self._run(
            FakeGH(),
            [
                "--channel-id", "fah-shell-1",
                "--expected-head-sha", HEAD_SHA,
                "--reviewer-app-id", str(REVIEWER_APP_ID),
                "--manage-app-id", str(REVIEWER_APP_ID),
                "--pause-value", "false",
            ],
        )
        self.assertEqual(rc, 1)

    def _merge_argv(
        self, tmp: str, policy: mdm.ChannelPolicy, channel_id: str
    ) -> list[str]:
        return [
            "--channel-id",
            channel_id,
            "--manifest",
            self._single_channel_manifest(tmp, policy),
            "--expected-head-sha",
            HEAD_SHA,
            "--reviewer-app-id",
            str(REVIEWER_APP_ID),
            "--manage-app-id",
            str(MANAGE_APP_ID),
            "--pause-value",
            "false",
            "--lane",
            policy.repository,
        ]

    def test_main_forwards_review_fix_to_core_after_reject(self) -> None:
        policy = _enabled_fixture(POLICIES["core-233"])
        gh = FakeGH(
            policy=policy,
            files=list(policy.allowed_paths or ()),
            native_runs=[native_run("test")],
            dispatched_reviews=[reject_run(id=301)],
        )
        with tempfile.TemporaryDirectory() as tmp:
            rc, data = self._run(gh, self._merge_argv(tmp, policy, "core-233"))
        self.assertEqual(rc, 1)
        self.assertFalse(data and data["merged"])
        self.assertEqual(len(gh.core_dispatches), 1)
        path, payload = gh.core_dispatches[0]
        self.assertTrue(path.startswith(f"/repos/{mdm.CORE_REPO}/dispatches"))
        self.assertEqual(payload["event_type"], "review-fix")
        spec = payload["client_payload"]
        self.assertEqual(spec["repo"], policy.repository)
        self.assertEqual(spec["pr"], policy.pr)
        self.assertEqual(spec["head_sha"], HEAD_SHA)
        self.assertEqual(spec["head_ref"], policy.head_ref)
        # Реальный base PR, не head: work отвергает base==head.
        self.assertEqual(spec["base_sha"], "c" * 40)
        self.assertNotEqual(spec["base_sha"], spec["head_sha"])
        # Успешная доставка не оставляет retryable-маркера.
        self.assertNotIn("forward_error", data or {})
        self.assertNotIn("error_class", data or {})

    def test_main_forward_review_fix_failure_marks_result_retryable(self) -> None:
        # 422 от repository_dispatch не должен молча терять review-fix:
        # artifact несёт retryable-маркер, по которому train повторит merger.
        policy = _enabled_fixture(POLICIES["core-233"])
        gh = FakeGH(
            policy=policy,
            files=list(policy.allowed_paths or ()),
            native_runs=[native_run("test")],
            dispatched_reviews=[reject_run(id=301)],
            core_dispatch_error=GitHubError(422, "Unprocessable Entity"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            rc, data = self._run(gh, self._merge_argv(tmp, policy, "core-233"))
        self.assertEqual(rc, 1)
        self.assertFalse(data and data["merged"])
        self.assertEqual(gh.core_dispatches, [])
        self.assertIsNotNone(data)
        self.assertEqual(data["error_class"], "retryable")
        forward = data["forward_error"]
        self.assertEqual(forward["error_class"], "retryable")
        self.assertEqual(forward["events"], ["review-fix"])
        # Только класс и имена событий: payload и секреты в artifact не пишем.
        self.assertEqual(set(forward), {"error_class", "events"})
        self.assertNotIn("client_payload", json.dumps(forward))

    def test_main_skips_review_fix_dispatch_for_invalid_head_ref(self) -> None:
        # "feat/x." проходит REF_RE канала, но core отклоняет tail-'.' ветки:
        # такой dispatch только сделал бы job в core красным.
        policy = _enabled_fixture(
            replace(POLICIES["core-233"], head_ref="feat/x.")
        )
        gh = FakeGH(
            policy=policy,
            files=list(policy.allowed_paths or ()),
            native_runs=[native_run("test")],
            dispatched_reviews=[reject_run(id=301)],
        )
        with tempfile.TemporaryDirectory() as tmp:
            rc, _data = self._run(gh, self._merge_argv(tmp, policy, "core-233"))
        self.assertEqual(rc, 1)
        self.assertEqual(gh.core_dispatches, [])

    def test_main_skips_review_fix_dispatch_for_base_equal_head(self) -> None:
        # work отвергает base_sha==head_sha: такой dispatch гарантированно
        # потерялся бы, поэтому merger его не отправляет.
        policy = _enabled_fixture(POLICIES["core-233"])
        gh = FakeGH(
            policy=policy,
            files=list(policy.allowed_paths or ()),
            native_runs=[native_run("test")],
            dispatched_reviews=[reject_run(id=301)],
            base_sha=HEAD_SHA,
        )
        with tempfile.TemporaryDirectory() as tmp:
            rc, _data = self._run(gh, self._merge_argv(tmp, policy, "core-233"))
        self.assertEqual(rc, 1)
        self.assertEqual(gh.core_dispatches, [])

    def test_main_sanitizes_control_chars_in_review_fix_payload(self) -> None:
        policy = _enabled_fixture(POLICIES["core-233"])
        gh = FakeGH(
            policy=policy,
            files=list(policy.allowed_paths or ()),
            native_runs=[native_run("test")],
            dispatched_reviews=[
                reject_run(
                    id=301,
                    output={
                        "title": "meta-review: reject",
                        "summary": "Verdict: reject\r\n\r- line\x0b",
                    },
                )
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            self._run(gh, self._merge_argv(tmp, policy, "core-233"))
        self.assertEqual(len(gh.core_dispatches), 1)
        payload = gh.core_dispatches[0][1]["client_payload"]
        blob = json.dumps(payload)
        self.assertNotIn("\r", blob)
        self.assertNotIn("\x0b", blob)
        self.assertIn("Verdict: reject", payload["spec"]["summary"])

    def test_main_masks_secret_in_forwarded_review_fix(self) -> None:
        policy = _enabled_fixture(POLICIES["core-233"])
        secret = "ghp_" + "B" * 30
        gh = FakeGH(
            policy=policy,
            files=list(policy.allowed_paths or ()),
            native_runs=[native_run("test")],
            dispatched_reviews=[
                reject_run(
                    id=301,
                    output={
                        "title": "meta-review: reject",
                        "summary": "Verdict: reject\n\n- leak " + secret,
                    },
                )
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            self._run(gh, self._merge_argv(tmp, policy, "core-233"))
        self.assertEqual(len(gh.core_dispatches), 1)
        payload = gh.core_dispatches[0][1]
        self.assertNotIn(secret, json.dumps(payload))

    def test_main_forwards_merge_failure_not_review_fix_for_stale(self) -> None:
        policy = _enabled_fixture(POLICIES["core-233"])
        gh = FakeGH(
            policy=policy,
            files=list(policy.allowed_paths or ()),
            native_runs=[native_run("test")],
            dispatched_reviews=[stale_run(id=401), stale_run(id=402)],
        )
        with tempfile.TemporaryDirectory() as tmp:
            rc, data = self._run(gh, self._merge_argv(tmp, policy, "core-233"))
        self.assertEqual(rc, 1)
        self.assertIsNone((data or {}).get("review_fix_spec"))
        self.assertEqual(len(gh.core_dispatches), 1)
        self.assertEqual(gh.core_dispatches[0][1]["event_type"], "merge-failure")
        self.assertNotIn("forward_error", data or {})

    def test_main_forward_merge_failure_failure_marks_result_retryable(self) -> None:
        policy = _enabled_fixture(POLICIES["core-233"])
        gh = FakeGH(
            policy=policy,
            files=list(policy.allowed_paths or ()),
            native_runs=[native_run("test")],
            dispatched_reviews=[stale_run(id=401), stale_run(id=402)],
            core_dispatch_error=GitHubError(502, "Bad Gateway"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            rc, data = self._run(gh, self._merge_argv(tmp, policy, "core-233"))
        self.assertEqual(rc, 1)
        self.assertEqual(gh.core_dispatches, [])
        self.assertIsNotNone(data)
        self.assertEqual(data["error_class"], "retryable")
        self.assertEqual(data["forward_error"]["events"], ["merge-failure"])

    def test_main_requires_token(self) -> None:
        rc, _data = self._run(
            FakeGH(),
            [
                "--channel-id", "fah-shell-1",
                "--expected-head-sha", HEAD_SHA,
                "--reviewer-app-id", str(REVIEWER_APP_ID),
                "--manage-app-id", str(MANAGE_APP_ID),
                "--pause-value", "false",
            ],
            token=None,
        )
        self.assertEqual(rc, 1)


class UnconfirmedLabelGateTest(unittest.TestCase):
    """План 1.2: merger отказывает fail-closed, пока на PR unconfirmed-лейбл."""

    def test_merger_refuses_labeled_pr_before_any_mutation(self) -> None:
        gh = FakeGH(labels=[{"name": mdm.DEFAULT_PR_UNCONFIRMED_LABEL}])
        with self.assertRaises(mdm.UnconfirmedLabelError) as ctx:
            merge(gh)
        self.assertIn(mdm.DEFAULT_PR_UNCONFIRMED_LABEL, str(ctx.exception))
        self.assertEqual(gh.merge_calls, [])
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.core_dispatches, [])
        self.assertFalse(ctx.exception.content_reject)
        self.assertTrue(getattr(ctx.exception, "deferred", False))

    def test_unlabeled_pr_merges(self) -> None:
        gh = FakeGH(labels=[{"name": "harness:task"}])
        result = merge(gh)
        self.assertTrue(result["merged"])
        self.assertEqual(len(gh.merge_calls), 1)

    def test_label_appearing_before_put_blocks_merge(self) -> None:
        # TOCTOU: на первом снимке лейбла нет, до review он появился --
        # перед PUT merge гейт обязан отказать.
        gh = FakeGH(
            labels=[],
            review_runs=[review_run()],
            labels_after_dispatch=[{"name": mdm.DEFAULT_PR_UNCONFIRMED_LABEL}],
        )
        with self.assertRaises(mdm.UnconfirmedLabelError):
            merge(gh)
        self.assertEqual(gh.merge_calls, [])

    def test_broken_labels_field_is_fail_closed(self) -> None:
        gh = FakeGH()
        gh.pull_states[TEST_POLICY.pr] = {"labels": "broken"}
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            merge(gh)
        self.assertNotIsInstance(ctx.exception, mdm.UnconfirmedLabelError)
        self.assertEqual(gh.merge_calls, [])

    def test_deferred_refusal_does_not_emit_merge_failure_signal(self) -> None:
        gh = FakeGH(labels=[{"name": mdm.DEFAULT_PR_UNCONFIRMED_LABEL}])
        result: dict = {}
        with self.assertRaises(mdm.UnconfirmedLabelError):
            merge(gh, result=result)
        result["reason"] = "deferred"
        self.assertIsNone(
            mdm.build_merge_failure_signal(
                mdm.UnconfirmedLabelError("x"), result
            )
        )

    def test_main_marks_result_deferred_and_exits_nonzero(self) -> None:
        gh = FakeGH(labels=[{"name": mdm.DEFAULT_PR_UNCONFIRMED_LABEL}])
        with tempfile.TemporaryDirectory() as tmp:
            out = str(Path(tmp) / "result.json")
            argv = [
                "--channel-id", TEST_POLICY.channel_id,
                "--manifest", str(Path(tmp) / "channels.yml"),
                "--expected-head-sha", HEAD_SHA,
                "--reviewer-app-id", str(REVIEWER_APP_ID),
                "--manage-app-id", str(MANAGE_APP_ID),
                "--pause-value", "false",
                "--lane", TEST_POLICY.repository,
                "--out", out,
            ]
            Path(argv[3]).write_text(
                policy_document_bytes(TEST_POLICY).decode("utf-8"),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"GH_TOKEN": "test-token"}), mock.patch.object(
                mdm, "GitHub", return_value=gh
            ), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc = mdm.main(argv)
            data = json.loads(Path(out).read_text(encoding="utf-8"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["merged"])
        self.assertTrue(data.get("deferred"))
        self.assertIn(mdm.DEFAULT_PR_UNCONFIRMED_LABEL, data["reason"])
        self.assertNotIn("merge_failure_signal", data)


class UnconfirmedLabelConfigTest(unittest.TestCase):
    """Имя лейбла: fah.config.yml unconfirmed -> env override -> default."""

    def test_canonical_config_section(self) -> None:
        doc = yaml.safe_load((ROOT / "fah.config.yml").read_text(encoding="utf-8"))
        section = doc["unconfirmed"]
        self.assertEqual(
            section[mdm.PR_UNCONFIRMED_LABEL_ENV],
            mdm.DEFAULT_PR_UNCONFIRMED_LABEL,
        )
        self.assertEqual(mdm.pr_unconfirmed_label({}), mdm.DEFAULT_PR_UNCONFIRMED_LABEL)

    def test_env_overrides_config(self) -> None:
        self.assertEqual(
            mdm.pr_unconfirmed_label(
                {mdm.PR_UNCONFIRMED_LABEL_ENV: "hold:unconfirmed"}
            ),
            "hold:unconfirmed",
        )

    def test_garbage_falls_back_to_default_with_warning(self) -> None:
        for raw in ("bad label!", 123):
            with self.subTest(raw=raw):
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    value = mdm.pr_unconfirmed_label(
                        {mdm.PR_UNCONFIRMED_LABEL_ENV: raw}
                    )
                self.assertEqual(value, mdm.DEFAULT_PR_UNCONFIRMED_LABEL)
                self.assertIn("WARNING", stderr.getvalue())
                self.assertIn(mdm.PR_UNCONFIRMED_LABEL_ENV, stderr.getvalue())

    def test_workflow_passes_label_variable(self) -> None:
        doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8")) or {}
        steps = (doc.get("jobs") or {}).get("merge", {}).get("steps") or []
        step = next(
            s for s in steps if s.get("name") == "Merge manual-channel PR"
        )
        self.assertEqual(
            step["env"][mdm.PR_UNCONFIRMED_LABEL_ENV],
            "${{ vars." + mdm.PR_UNCONFIRMED_LABEL_ENV + " }}",
        )


class WorkflowTest(unittest.TestCase):
    @staticmethod
    def _doc() -> dict:
        return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8")) or {}

    @staticmethod
    def _step(doc: dict, name: str) -> dict:
        steps = (doc.get("jobs") or {}).get("merge", {}).get("steps") or []
        return next(step for step in steps if step.get("name") == name)

    def test_workflow_has_only_workflow_dispatch_and_inputs(self) -> None:
        doc = self._doc()
        triggers = doc.get("on", doc.get(True))
        self.assertEqual(set(triggers), {"workflow_dispatch"})
        inputs = triggers["workflow_dispatch"]["inputs"]
        self.assertEqual(
            set(inputs), {"channel_id", "expected_head_sha", "lane", "policy_ref"}
        )
        self.assertTrue(inputs["channel_id"]["required"])
        self.assertTrue(inputs["expected_head_sha"]["required"])
        # policy_ref -- данные, а не обязательный ref запуска: default main.
        self.assertFalse(inputs["policy_ref"]["required"])
        self.assertEqual(inputs["policy_ref"]["type"], "string")
        self.assertEqual(inputs["policy_ref"]["default"], "main")
        # Пустой lane невозможен на уровне GitHub: input required.
        self.assertTrue(inputs["lane"]["required"])
        self.assertEqual(inputs["lane"]["type"], "string")

    def test_concurrency_is_one_group_per_repo_lane(self) -> None:
        doc = self._doc()
        # Один repository = одна полоса; разные repository параллельны.
        # lane обязателен, fallback-группы 'default' нет.
        self.assertEqual(
            doc["concurrency"]["group"],
            "manage-manual-dev-merge-${{ inputs.lane }}",
        )
        self.assertNotIn("default", doc["concurrency"]["group"])
        self.assertIs(doc["concurrency"]["cancel-in-progress"], False)

    def test_merge_job_timeout_covers_review_retry_budget(self) -> None:
        doc = self._doc()
        job = (doc.get("jobs") or {}).get("merge") or {}
        # 2 попытки meta-review × MAX_REVIEW_WAIT_SECONDS (900s, workflow
        # может передать больше, скрипт ужимает) + merge/read-back overhead
        # с запасом вмещаются в 120 минут.
        self.assertEqual(job.get("timeout-minutes"), 120)
        self.assertLessEqual(mdm.MAX_REVIEW_WAIT_SECONDS * 2, 120 * 60)

    def test_merge_job_has_main_branch_ref_guard(self) -> None:
        # Паритет с merge-train: workflow_dispatch с не-main ветки исполнял бы
        # workflow ветки с секретами и App-токеном.
        doc = self._doc()
        job = (doc.get("jobs") or {}).get("merge") or {}
        self.assertEqual(
            job.get("if"),
            "github.event_name != 'workflow_dispatch' "
            "|| github.ref == 'refs/heads/main'",
        )

    def test_operator_gate_is_fail_closed(self) -> None:
        doc = self._doc()
        gate = self._step(doc, "Operator gate")
        self.assertEqual(gate["env"]["OPERATOR"], "${{ vars.HARNESS_OPERATOR }}")
        self.assertIn('if [ -z "$OPERATOR" ]; then', gate["run"])
        self.assertIn('if [ "$ACTOR" != "$OPERATOR" ]; then', gate["run"])

    def test_operator_gate_trusted_bot_actor_is_exact_not_wildcard(self) -> None:
        gate = self._step(self._doc(), "Operator gate")
        self.assertEqual(
            gate["env"]["MERGER_BOT_ACTOR"],
            "free-autonomy-harness-settings[bot]",
        )
        self.assertNotIn(
            "*",
            gate["env"]["MERGER_BOT_ACTOR"],
            "bot actor должен быть явным login'ом, без wildcard",
        )

    def _run_gate(
        self, *, actor: str, operator: str | None
    ) -> subprocess.CompletedProcess[str]:
        gate = self._step(self._doc(), "Operator gate")
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in {"ACTOR", "OPERATOR", "MERGER_BOT_ACTOR"}
        }
        env["ACTOR"] = actor
        env["MERGER_BOT_ACTOR"] = gate["env"]["MERGER_BOT_ACTOR"]
        if operator is not None:
            env["OPERATOR"] = operator
        return subprocess.run(
            ["/bin/bash", "-c", gate["run"]],
            env=env,
            text=True,
            capture_output=True,
        )

    def test_operator_gate_allows_human_operator(self) -> None:
        proc = self._run_gate(actor="beassaf01", operator="beassaf01")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_operator_gate_allows_trusted_merger_bot_without_operator_var(self) -> None:
        # Merge-train dispatch идёт от App, поэтому bot разрешён и без
        # HARNESS_OPERATOR; пустая var блокирует только людей.
        proc = self._run_gate(
            actor="free-autonomy-harness-settings[bot]", operator=None
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_operator_gate_rejects_foreign_actor(self) -> None:
        proc = self._run_gate(actor="evil[bot]", operator="beassaf01")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("не является HARNESS_OPERATOR", proc.stdout)

    def test_operator_gate_rejects_other_harness_bot(self) -> None:
        proc = self._run_gate(
            actor="free-autonomy-harness-bot[bot]", operator="beassaf01"
        )
        self.assertNotEqual(proc.returncode, 0)

    def test_operator_gate_rejects_wildcard_bot_actor(self) -> None:
        proc = self._run_gate(actor="*[bot]", operator="beassaf01")
        self.assertNotEqual(proc.returncode, 0)

    def test_operator_gate_fails_closed_without_operator_var(self) -> None:
        proc = self._run_gate(actor="beassaf01", operator=None)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("HARNESS_OPERATOR", proc.stdout)

    def test_app_preflight_and_token_scope(self) -> None:
        doc = self._doc()
        preflight = self._step(doc, "Preflight App identities")
        self.assertNotIn("secrets.APP_ID", WORKFLOW.read_text(encoding="utf-8"))
        self.assertEqual(preflight["env"]["REVIEW_APP_ID"], "${{ secrets.REVIEWER_APP_ID }}")
        self.assertEqual(preflight["env"]["MANAGE_APP_ID"], "${{ secrets.MANAGE_APP_ID }}")
        self.assertIn('if [ "$REVIEW_APP_ID" = "$MANAGE_APP_ID" ]; then', preflight["run"])
        token = self._step(doc, "Admin App token")
        self.assertEqual(
            token["with"]["repositories"],
            "fah-core,fah-work,fah-console,fah-connection,fah-shell,fah-docs,"
            "fah-verify,dev-oauth,fah-manage-settings,fah-proxy",
        )
        self.assertFalse(
            [
                key
                for key in token["with"]
                if str(key).startswith("permission-")
            ],
            "Admin App token не должен добавлять отдельные permission-* scopes",
        )

    def test_token_scope_covers_enabled_channel_repositories(self) -> None:
        doc = self._doc()
        token = self._step(doc, "Admin App token")
        scopes = {
            repo.strip()
            for repo in str(token["with"]["repositories"]).split(",")
            if repo.strip()
        }
        # fah-connection has no enabled channel in this frozen manifest yet,
        # but its channel (fah-connection#6) must not be dispatched until
        # the Admin App token is scoped to it.
        self.assertIn("fah-connection", scopes)
        enabled_repos = {
            policy.repository.rsplit("/", 1)[-1]
            for policy in POLICIES.values()
            if policy.enabled
        }
        uncovered = enabled_repos - scopes
        self.assertEqual(
            sorted(uncovered),
            [],
            "enabled channel repositories missing from Admin App token scope: "
            + ", ".join(sorted(uncovered)),
        )

    def test_merge_step_uses_env_not_raw_input_interpolation(self) -> None:
        doc = self._doc()
        step = self._step(doc, "Merge manual-channel PR")
        self.assertEqual(step["env"]["CHANNEL_ID"], "${{ inputs.channel_id }}")
        self.assertEqual(
            step["env"]["EXPECTED_HEAD_SHA"], "${{ inputs.expected_head_sha }}"
        )
        self.assertEqual(
            step["env"]["POLICY_REF"], "${{ inputs.policy_ref || 'main' }}"
        )
        self.assertEqual(step["env"]["LANE"], "${{ inputs.lane }}")
        self.assertIn('--channel-id "$CHANNEL_ID"', step["run"])
        self.assertIn('--expected-head-sha "$EXPECTED_HEAD_SHA"', step["run"])
        self.assertIn('--policy-ref "$POLICY_REF"', step["run"])
        self.assertIn('--lane "$LANE"', step["run"])
        self.assertNotIn("${{ inputs.", step["run"])

    def test_workflow_has_no_force_or_automatic_trigger(self) -> None:
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertNotIn("repository_dispatch", text)
        self.assertNotIn("--force", text)
        self.assertNotIn("FORCE_MERGE=", text)
        self.assertNotIn("update-branch", text)


if __name__ == "__main__":
    unittest.main()
