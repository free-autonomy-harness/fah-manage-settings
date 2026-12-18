#!/usr/bin/env python3
"""Автономный последовательный merge-train для manual-dev каналов.

Train ничего не мержит сам. Он читает frozen ``manual-dev-channels.yml``,
находит первый канал, который заведомо готов к trusted merge, и делает РОВНО
ОДИН ``workflow_dispatch`` workflow ``manage / manual-dev-merge`` с теми же
входами, что и ручной запуск: ``channel_id`` + exact ``expected_head_sha``.
Все real гейты (fresh meta-review, native checks, paths, pause, TOCTOU,
сам merge) остаются внутри ``scripts/manual_dev_merge.py``; train только
решает, стоит ли будить merger, и не создаёт собственных статусов.

Почему один dispatch за прогон: у ``manual-dev-merge`` concurrency group без
cancellation, а новый queued run отменяет предыдущий pending. Параллельные
dispatch'и бессмысленны и опасны, поэтому train сам последовательный:
один готовый канал -> один dispatch -> (опционально --wait) terminal result,
следующий цикл запускается событием завершения merger'а или cron-watchdog'ом.

Режимы запуска (workflow ``merge-train.yml``):

* ``workflow_run`` completed от ``manual-dev-merge`` -- event-driven
  продолжение цепочки; default = apply;
* ``schedule`` */15 -- fallback-watchdog; workflow явно передаёт --apply;
* ``workflow_dispatch`` -- ручной запуск; default = dry-run, реальный
  dispatch только при явном ``dry_run=false``.

Готовность канала (fail-closed, всё перечисленное обязательно):

1. канал ``enabled: true`` в frozen policy;
2. PR открыт, не draft, не merged, repository/base/head/PR/SHA совпадают с
   каналом (reuse ``manual_dev_merge.validate_pr``);
3. ``HARNESS_PAUSED`` известен и не true (manage-repo + target-repo);
4. Files API отдаёт полный список, literal paths PR == ``allowed_paths``
   (или проходят проверки канала при ``allowed_paths: null``);
5. каждый native check канала -- completed success на exact head SHA от
   App, не являющегося reviewer/merger;
6. нет cached reject meta-review на exact SHA; ``unavailable`` допускает
   не более одного автоматического повтора на SHA (лимит
   ``MAX_UNAVAILABLE_RETRIES`` check run'ов unavailable);
7. нет active (queued/in_progress) run'а ``manual-dev-merge``;
8. по истории runs с этим ``expected_head_sha`` нет уже merged/success
   dispatch'а и нет нерассмотренного failure; повтор разрешён только после
   unavailable в пределах лимита;
9. actor, которым будет запущен merger, допускается его operator gate
   (``HARNESS_OPERATOR``), иначе apply отказывается до dispatch'а.

Никаких direct merge/force/самодельных check-run'ов: единственная
мутирующая операция -- ``POST .../actions/workflows/manual-dev-merge.yml/
dispatches``.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))

import manual_dev_merge as mdm  # noqa: E402
from gh import GitHub, GitHubError  # noqa: E402

OWNER = "free-autonomy-harness"
MANAGE_REPO = "free-autonomy-harness/fah-manage-settings"
DEFAULT_MANIFEST = ROOT / "manual-dev-channels.yml"

MERGER_WORKFLOW_FILE = "manual-dev-merge.yml"
MERGER_WORKFLOW_NAME = "manage / manual-dev-merge"
TRAIN_WORKFLOW_FILE = "merge-train.yml"
TRAIN_WORKFLOW_NAME = "manage / merge-train"
POLICY_FILE = "manual-dev-channels.yml"
RESULT_ARTIFACT = "manual-dev-merge-result"

ACTIVE_STATUSES = frozenset(
    {"queued", "in_progress", "waiting", "pending", "requested"}
)
# Сколько unavailable meta-review check run'ов на exact SHA допустимо, прежде
# чем train перестаёт повторять dispatch. Merger внутри одного run'а делает
# ровно один повтор после unavailable; два unavailable run'а означают, что
# этот лимит уже исчерпан, и новый dispatch ничего не изменит.
MAX_UNAVAILABLE_RETRIES = 2
MAX_RUN_PAGES = 10
DEFAULT_RUN_HISTORY = 30
DEFAULT_WAIT_TIMEOUT = 1800.0
DEFAULT_POLL_INTERVAL = 15.0


class MergeTrainError(RuntimeError):
    """Fail-closed ошибка конфигурации/состояния train'а."""


# ------------------------------------------------------------------- policy
def load_channels(path: Path) -> dict[str, mdm.ChannelPolicy]:
    """Строгая frozen policy; train работает только с enabled каналами."""
    policies = mdm.load_policy(path)
    return {cid: p for cid, p in policies.items() if p.enabled}


def is_self_channel(policy: mdm.ChannelPolicy) -> bool:
    """Self-канал policy-PR: меняет manual-dev-channels.yml в этом же репо."""
    return (
        policy.repository.casefold() == MANAGE_REPO.casefold()
        and policy.allowed_paths is not None
        and POLICY_FILE in policy.allowed_paths
    )


def dispatch_ref(policy: mdm.ChannelPolicy) -> str:
    """Ref для workflow_dispatch.

    Обычный канал: workflow и policy читаются из base-ветки (main). Self-канал
    policy-PR: новый канал существует только в ветке самого PR, поэтому
    dispatch идёт в ``head_ref`` -- иначе merger не увидит channel_id.
    """
    if is_self_channel(policy):
        return policy.head_ref
    return policy.base_ref


# -------------------------------------------------------------------- event
@dataclass(frozen=True)
class EventContext:
    name: str = ""
    workflow_name: str = ""
    workflow_path: str = ""
    run_id: int = 0
    status: str = ""
    conclusion: str = ""

    @property
    def is_merger_workflow(self) -> bool:
        if self.workflow_name == MERGER_WORKFLOW_NAME:
            return True
        return self.workflow_path.endswith("/" + MERGER_WORKFLOW_FILE)

    @property
    def is_train_workflow(self) -> bool:
        if self.workflow_name == TRAIN_WORKFLOW_NAME:
            return True
        return self.workflow_path.endswith("/" + TRAIN_WORKFLOW_FILE)

    @property
    def ignored(self) -> bool:
        """workflow_run от собственного workflow не должен запускать цикл."""
        if self.name != "workflow_run":
            return False
        return self.is_train_workflow or not self.is_merger_workflow

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "workflow": self.workflow_name or self.workflow_path,
            "run_id": self.run_id,
            "status": self.status,
            "conclusion": self.conclusion,
        }


def read_event(name: str, path: str | None) -> EventContext:
    """Разобрать GITHUB_EVENT_PATH; вне Actions payload пустой."""
    if not name:
        return EventContext()
    if not path or not Path(path).is_file():
        return EventContext(name=name)
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MergeTrainError(f"не читается event payload {path}: {exc}") from exc
    if not isinstance(payload, dict):
        return EventContext(name=name)
    run = payload.get("workflow_run")
    if not isinstance(run, dict):
        return EventContext(name=name)
    run_id = run.get("id")
    return EventContext(
        name=name,
        workflow_name=str(run.get("name") or ""),
        workflow_path=str(run.get("path") or ""),
        run_id=int(run_id) if isinstance(run_id, int) and run_id > 0 else 0,
        status=str(run.get("status") or ""),
        conclusion=str(run.get("conclusion") or ""),
    )


def resolve_mode(
    *, event_name: str, dry_run: bool, apply: bool
) -> str:
    """Явные флаги сильнее default'а; event-driven default = apply."""
    if dry_run and apply:
        raise MergeTrainError("--dry-run и --apply взаимоисключающие")
    if apply:
        return "apply"
    if dry_run:
        return "dry_run"
    return "apply" if event_name == "workflow_run" else "dry_run"


# --------------------------------------------------------------------- runs
def list_workflow_runs(
    gh: Any, repo: str, workflow_file: str, *, max_runs: int
) -> list[dict[str, Any]]:
    """Последние runs workflow'а, новые первыми; все страницы до max_runs."""
    runs: list[dict[str, Any]] = []
    page = 1
    while len(runs) < max_runs and page <= MAX_RUN_PAGES:
        data = gh.get(
            f"/repos/{repo}/actions/workflows/{workflow_file}/runs"
            f"?per_page=100&page={page}"
        ) or {}
        if not isinstance(data, dict):
            raise MergeTrainError("GitHub вернул неожиданный payload workflow runs")
        page_runs = data.get("workflow_runs") or []
        if not isinstance(page_runs, list):
            raise MergeTrainError("GitHub вернул неожиданный payload workflow runs")
        runs.extend(run for run in page_runs if isinstance(run, dict))
        if len(page_runs) < 100:
            break
        page += 1
    return runs[:max_runs]


def _run_int_id(run: dict[str, Any]) -> int:
    try:
        return int(run.get("id") or 0)
    except (TypeError, ValueError):
        return 0


def active_run(runs: list[dict[str, Any]]) -> dict[str, Any] | None:
    for run in runs:
        if str(run.get("status") or "") in ACTIVE_STATUSES:
            return run
    return None


# ------------------------------------------------------- dispatch history
@dataclass(frozen=True)
class DispatchRecord:
    run_id: int
    status: str
    conclusion: str
    head_sha: str
    merged: bool


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


def _download_artifact_bytes(gh: Any, url: str) -> bytes:
    """Скачать artifact zip: DI-хук ``download`` или raw HTTP с токеном."""
    download = getattr(gh, "download", None)
    if callable(download):
        return download(url)
    token = str(getattr(gh, "token", "") or "")
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "free-autonomy-harness-merge-train",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=60) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        if exc.code not in (301, 302, 303, 307, 308):
            raise
        location = exc.headers.get("Location", "")
        if not location:
            raise
        # Presigned storage URL: Authorization на чужой host отправлять нельзя.
        with urllib.request.urlopen(location, timeout=60) as response:
            return response.read()


def artifact_result(gh: Any, artifact: dict[str, Any]) -> dict[str, Any] | None:
    """Прочитать manual-dev-merge-result.json из artifact zip (best-effort)."""
    url = str(artifact.get("archive_download_url") or "")
    if not url:
        return None
    try:
        raw = _download_artifact_bytes(gh, url)
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            for name in archive.namelist():
                if name.endswith("manual-dev-merge-result.json"):
                    data = json.loads(archive.read(name))
                    return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001 -- history только оптимизация/лог
        return None
    return None


def run_result(gh: Any, repo: str, run: dict[str, Any]) -> dict[str, Any] | None:
    """expected_head_sha/merged из result-artifact завершённого run'а.

    Workflow run payload НЕ содержит inputs workflow_dispatch, поэтому
    единственный durable след входа -- artifact, который merger грузит
    всегда (``if: always()``).
    """
    run_id = _run_int_id(run)
    if run_id <= 0 or str(run.get("status") or "") != "completed":
        return None
    try:
        artifacts = gh.get(
            f"/repos/{repo}/actions/runs/{run_id}/artifacts"
        ) or {}
    except GitHubError:
        return None
    if not isinstance(artifacts, dict):
        return None
    for artifact in artifacts.get("artifacts") or []:
        if not isinstance(artifact, dict):
            continue
        if str(artifact.get("name") or "") != RESULT_ARTIFACT:
            continue
        if artifact.get("expired"):
            continue
        return artifact_result(gh, artifact)
    return None


class RunHistory:
    """Ленивый индекс expected_head_sha -> dispatch records по recent runs."""

    def __init__(
        self,
        gh: Any,
        repo: str,
        runs: list[dict[str, Any]],
        *,
        limit: int,
    ) -> None:
        self._gh = gh
        self._repo = repo
        self._runs = runs[: max(0, limit)]
        self._records: dict[str, list[DispatchRecord]] | None = None
        self.unattributed: list[int] = []

    def _build(self) -> None:
        records: dict[str, list[DispatchRecord]] = {}
        for run in self._runs:
            if str(run.get("status") or "") != "completed":
                continue
            result = run_result(self._gh, self._repo, run)
            if not isinstance(result, dict):
                self.unattributed.append(_run_int_id(run))
                continue
            head_sha = str(result.get("expected_head_sha") or "")
            if not mdm.SHA_RE.fullmatch(head_sha):
                self.unattributed.append(_run_int_id(run))
                continue
            records.setdefault(head_sha, []).append(
                DispatchRecord(
                    run_id=_run_int_id(run),
                    status=str(run.get("status") or ""),
                    conclusion=str(run.get("conclusion") or ""),
                    head_sha=head_sha,
                    merged=bool(result.get("merged")),
                )
            )
        self._records = records

    def for_sha(self, head_sha: str) -> list[DispatchRecord]:
        if self._records is None:
            self._build()
        return list((self._records or {}).get(head_sha, []))


# ------------------------------------------------------------------- review
@dataclass(frozen=True)
class ReviewState:
    kind: str  # none | reject | unavailable | success | pending
    reason: str
    unavailable_count: int = 0
    run_id: int = 0


def classify_meta_review(
    gh: Any,
    policy: mdm.ChannelPolicy,
    head_sha: str,
    reviewer_app_id: int,
) -> ReviewState:
    """Классификация ровно теми же правилами, что и внутри merger'а.

    ``_review_is_reject``/``_review_is_unavailable`` импортируются из
    manual_dev_merge, чтобы train и merger не разошлись в трактовке verdict.
    Без известного App ID reviewer'а любой failure считается reject
    (fail-closed: provenance проверить нельзя).
    """
    runs = mdm.list_check_runs(gh, policy.repository, head_sha, mdm.REVIEW_CHECK_NAME)
    if reviewer_app_id > 0:
        candidates = mdm.review_runs_for_sha(runs, head_sha, reviewer_app_id, set())
    else:
        candidates = [
            run
            for run in runs
            if str(run.get("name") or "") == mdm.REVIEW_CHECK_NAME
            and str(run.get("head_sha") or "") == head_sha
        ]
    if not candidates:
        return ReviewState(kind="none", reason="meta-review на exact SHA ещё нет")
    latest = max(candidates, key=mdm._run_id)
    unavailable_count = sum(
        1 for run in candidates if mdm._review_is_unavailable(run)
    )
    status = str(latest.get("status") or "")
    conclusion = str(latest.get("conclusion") or "")
    run_id = mdm._run_id(latest)
    if status != "completed":
        return ReviewState(
            kind="pending",
            reason=f"meta-review ещё выполняется ({status or 'missing'}), check id={run_id}",
            unavailable_count=unavailable_count,
            run_id=run_id,
        )
    if reviewer_app_id <= 0 and conclusion == "failure":
        return ReviewState(
            kind="reject",
            reason=(
                f"meta-review failure без известного reviewer App ID — "
                f"трактуется как reject (fail-closed), check id={run_id}"
            ),
            unavailable_count=unavailable_count,
            run_id=run_id,
        )
    if mdm._review_is_reject(latest):
        return ReviewState(
            kind="reject",
            reason=(
                f"cached meta-review reject на exact SHA: check id={run_id}; "
                "нужен новый SHA после исправления причин reject"
            ),
            unavailable_count=unavailable_count,
            run_id=run_id,
        )
    if mdm._review_is_unavailable(latest):
        return ReviewState(
            kind="unavailable",
            reason=(
                f"meta-review verdict=unavailable (check id={run_id}); "
                f"unavailable runs на SHA: {unavailable_count}"
            ),
            unavailable_count=unavailable_count,
            run_id=run_id,
        )
    if conclusion == "success":
        return ReviewState(
            kind="success",
            reason=f"старый meta-review success (check id={run_id})",
            unavailable_count=unavailable_count,
            run_id=run_id,
        )
    return ReviewState(
        kind="reject",
        reason=(
            f"meta-review завершён {conclusion or 'none'} без unavailable-признака "
            f"– трактуется как reject, check id={run_id}"
        ),
        unavailable_count=unavailable_count,
        run_id=run_id,
    )


# ----------------------------------------------------------------- decision
@dataclass
class Decision:
    channel_id: str
    action: str  # dispatch | skip
    reason: str
    repository: str = ""
    pr: int = 0
    head_sha: str = ""
    dispatch_ref: str = ""

    @property
    def dispatch(self) -> bool:
        return self.action == "dispatch"

    def as_dict(self) -> dict[str, Any]:
        return {
            "channel_id": self.channel_id,
            "action": self.action,
            "reason": self.reason,
            "repository": self.repository,
            "pr": self.pr,
            "head_sha": self.head_sha,
            "dispatch_ref": self.dispatch_ref,
        }


def _skip(
    policy: mdm.ChannelPolicy, reason: str, head_sha: str = ""
) -> Decision:
    return Decision(
        channel_id=policy.channel_id,
        action="skip",
        reason=reason,
        repository=policy.repository,
        pr=policy.pr,
        head_sha=head_sha,
    )


def evaluate_channel(
    gh: Any,
    policy: mdm.ChannelPolicy,
    *,
    reviewer_app_id: int,
    manage_app_id: int,
    pause_value: str | None,
    history: RunHistory,
    exclude_head_sha: str = "",
) -> Decision:
    """Решить, готов ли канал; ничего не мутирует."""
    try:
        pr = mdm.get_pr(gh, policy)
    except (mdm.ManualDevMergeError, GitHubError) as exc:
        return _skip(policy, f"PR недоступен: {exc}")
    if pr.get("merged") or pr.get("merged_at"):
        return _skip(policy, "PR уже merged")
    state = str(pr.get("state") or "")
    if state != "open":
        return _skip(policy, f"PR не open (state={state or 'missing'})")
    head_sha = str((pr.get("head") or {}).get("sha") or "")
    if not mdm.SHA_RE.fullmatch(head_sha):
        return _skip(policy, "у PR нет exact 40-символьного head SHA")
    if exclude_head_sha and head_sha == exclude_head_sha:
        return _skip(
            policy,
            f"workflow_run event: SHA {head_sha[:12]} только что обработан merger'ом",
            head_sha,
        )

    try:
        mdm.validate_pr(pr, policy, head_sha, allow_blocked=True)
        mdm.validate_pr_context(pr, policy)
    except mdm.ManualDevMergeError as exc:
        return _skip(policy, str(exc), head_sha)

    if pause_value is not None:
        try:
            paused, pause_source = mdm.pause_state(
                gh, policy, explicit_value=pause_value
            )
        except mdm.ManualDevMergeError as exc:
            return _skip(policy, f"pause state неизвестен: {exc}", head_sha)
        if paused:
            return _skip(policy, f"HARNESS_PAUSED=true ({pause_source})", head_sha)

    try:
        entries = mdm.get_pr_files(gh, policy, pr)
        names = mdm.check_file_entries(
            entries, gh=gh, policy=policy, head_sha=head_sha
        )
        mdm.check_path_policy(names, policy)
    except mdm.ManualDevMergeError as exc:
        return _skip(policy, f"files/paths: {exc}", head_sha)

    try:
        mdm.native_check_verdict(
            gh,
            policy,
            head_sha,
            reviewer_app_id=reviewer_app_id,
            manage_app_id=manage_app_id,
        )
    except mdm.ManualDevMergeError as exc:
        return _skip(policy, f"native checks: {exc}", head_sha)

    review = classify_meta_review(gh, policy, head_sha, reviewer_app_id)
    if review.kind == "reject":
        return _skip(policy, review.reason, head_sha)
    if review.kind == "pending":
        return _skip(policy, review.reason, head_sha)
    if (
        review.kind == "unavailable"
        and review.unavailable_count >= MAX_UNAVAILABLE_RETRIES
    ):
        return _skip(
            policy,
            review.reason
            + f"; лимит автоматических повторов исчерпан ({MAX_UNAVAILABLE_RETRIES})",
            head_sha,
        )

    previous = history.for_sha(head_sha)
    active = [
        record for record in previous if record.status in ACTIVE_STATUSES
    ]
    if active:
        return _skip(
            policy,
            f"уже есть active merger run {active[0].run_id} для этого SHA",
            head_sha,
        )
    merged = [record for record in previous if record.merged]
    if merged:
        return _skip(
            policy,
            f"SHA уже смержен merger run {merged[0].run_id}",
            head_sha,
        )
    retry_after_unavailable = False
    if previous:
        latest = max(previous, key=lambda record: record.run_id)
        if latest.conclusion == "failure":
            if review.kind == "unavailable":
                retry_after_unavailable = True
            else:
                return _skip(
                    policy,
                    f"предыдущий dispatch (run {latest.run_id}) на этот SHA "
                    "завершился failure; без нового SHA не повторяем",
                    head_sha,
                )

    reason = "готов: PR open/non-draft, refs/SHA exact, files=allowed_paths, native success"
    if retry_after_unavailable:
        reason += "; повтор после meta-review unavailable (в пределах лимита)"
    return Decision(
        channel_id=policy.channel_id,
        action="dispatch",
        reason=reason,
        repository=policy.repository,
        pr=policy.pr,
        head_sha=head_sha,
        dispatch_ref=dispatch_ref(policy),
    )


# ------------------------------------------------------------------ actions
def dispatch_merger(
    gh: Any,
    repo: str,
    decision: Decision,
) -> dict[str, Any]:
    """Ровно один workflow_dispatch; перед ним повторно проверяется занятость."""
    runs = list_workflow_runs(
        gh, repo, MERGER_WORKFLOW_FILE, max_runs=10
    )
    busy = active_run(runs)
    if busy is not None:
        return {
            "dispatched": False,
            "reason": (
                f"перед dispatch появился active merger run {_run_int_id(busy)} "
                f"({busy.get('status')}) — dispatch отменён"
            ),
        }
    gh.post(
        f"/repos/{repo}/actions/workflows/{MERGER_WORKFLOW_FILE}/dispatches",
        {
            "ref": decision.dispatch_ref,
            "inputs": {
                "channel_id": decision.channel_id,
                "expected_head_sha": decision.head_sha,
            },
        },
    )
    return {
        "dispatched": True,
        "channel_id": decision.channel_id,
        "head_sha": decision.head_sha,
        "ref": decision.dispatch_ref,
    }


def wait_for_merger_run(
    gh: Any,
    repo: str,
    *,
    previous_run_ids: set[int],
    timeout: float,
    poll: float,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Дождаться terminal-состояния нового run'а (или timeout)."""
    deadline = clock() + max(0.0, timeout)
    while True:
        runs = list_workflow_runs(gh, repo, MERGER_WORKFLOW_FILE, max_runs=10)
        fresh = [
            run
            for run in runs
            if _run_int_id(run) > 0 and _run_int_id(run) not in previous_run_ids
        ]
        if fresh:
            run = max(fresh, key=_run_int_id)
            if str(run.get("status") or "") == "completed":
                return {
                    "run_id": _run_int_id(run),
                    "status": str(run.get("status") or ""),
                    "conclusion": str(run.get("conclusion") or ""),
                    "html_url": str(run.get("html_url") or ""),
                }
        if clock() >= deadline:
            return {"timeout": True, "reason": "timeout ожидания merger run"}
        sleep(max(0.01, poll))


# --------------------------------------------------------------------- main
def _parse_app_id(raw: Any, *, flag: str) -> int:
    text = str(raw or "").strip()
    if not text:
        return 0
    try:
        value = int(text, 10)
    except ValueError as exc:
        raise MergeTrainError(f"{flag}: не число: {raw!r}") from exc
    if value <= 0:
        raise MergeTrainError(f"{flag}: должен быть положительным App ID")
    return value


def _trigger_sha(gh: Any, repo: str, event: EventContext) -> str:
    """expected_head_sha завершившегося merger run'а (best-effort artifact)."""
    if event.run_id <= 0:
        return ""
    result = run_result(
        gh,
        repo,
        {
            "id": event.run_id,
            "status": event.status or "completed",
            "conclusion": event.conclusion,
        },
    )
    head_sha = str((result or {}).get("expected_head_sha") or "")
    return head_sha if mdm.SHA_RE.fullmatch(head_sha) else ""


def run_train(
    gh: Any,
    args: argparse.Namespace,
    event: EventContext,
    mode: str,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    plan: dict[str, Any] = {
        "mode": mode,
        "event": event.as_dict(),
        "exclude_head_sha": "",
        "operator_gate": {},
        "busy_run_id": 0,
        "decisions": [],
        "dispatched": None,
        "waited": None,
    }

    def emit() -> None:
        if args.out:
            Path(args.out).write_text(
                json.dumps(plan, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        print(json.dumps(plan, ensure_ascii=False, indent=2))

    if event.ignored:
        plan["reason"] = (
            f"workflow_run от {event.workflow_name or event.workflow_path or 'unknown'} "
            "игнорируется: train реагирует только на завершение manual-dev-merge"
        )
        emit()
        return 0
    if event.name == "workflow_run":
        if event.status != "completed" or not event.conclusion:
            plan["reason"] = (
                f"workflow_run не terminal (status={event.status or 'missing'}, "
                f"conclusion={event.conclusion or 'missing'})"
            )
            emit()
            return 0

    operator = str(args.merger_operator or "").strip()
    dispatch_actor = str(args.dispatch_actor or "").strip()
    compatible = not (
        operator and dispatch_actor and operator != dispatch_actor
    )
    plan["operator_gate"] = {
        "merger_operator": operator,
        "dispatch_actor": dispatch_actor,
        "compatible": compatible,
    }
    if not compatible and mode == "apply":
        plan["reason"] = (
            f"operator gate merger'а не пропустит dispatcher: "
            f"HARNESS_OPERATOR={operator!r}, actor dispatch={dispatch_actor!r}. "
            "Нужен follow-up: разрешить bot actor в manual-dev-merge.yml "
            "(как HARNESS_BOT_ACTOR в kernel-merge) или изменить HARNESS_OPERATOR."
        )
        print(f"merge_train: {plan['reason']}", file=sys.stderr)
        emit()
        return 1
    if not compatible:
        print(
            "merge_train: WARNING operator gate merger'а не пропустит "
            f"dispatcher ({operator!r} != {dispatch_actor!r}); dry-run продолжает план",
            file=sys.stderr,
        )

    pause_value = args.pause_value
    if pause_value is None:
        pause_value = os.environ.get("HARNESS_PAUSED")
    pause_text = str(pause_value or "").strip().lower()
    if pause_text == "":
        plan["reason"] = (
            "pause state неизвестен: HARNESS_PAUSED не задан — dispatch запрещён"
        )
        emit()
        return 2
    if pause_text == "true":
        plan["reason"] = "HARNESS_PAUSED=true: dispatch запрещён"
        emit()
        return 0
    if pause_text != "false":
        plan["reason"] = f"pause state неизвестен: {pause_value!r}"
        emit()
        return 2

    try:
        channels = load_channels(Path(args.manifest))
        reviewer_app_id = _parse_app_id(
            args.reviewer_app_id, flag="--reviewer-app-id"
        )
        manage_app_id = _parse_app_id(args.manage_app_id, flag="--manage-app-id")
    except (mdm.ManualDevMergeError, MergeTrainError) as exc:
        plan["reason"] = f"конфигурация: {exc}"
        emit()
        return 2

    runs = list_workflow_runs(gh, args.repo, MERGER_WORKFLOW_FILE, max_runs=10)
    busy = active_run(runs)
    if busy is not None:
        plan["busy_run_id"] = _run_int_id(busy)
        plan["reason"] = (
            f"manual-dev-merge уже active (run {_run_int_id(busy)}, "
            f"{busy.get('status')}) — новый dispatch запрещён"
        )
        emit()
        return 0

    if event.name == "workflow_run":
        exclude = _trigger_sha(gh, args.repo, event)
        plan["exclude_head_sha"] = exclude
        if not exclude:
            print(
                "merge_train: WARNING не удалось определить expected_head_sha "
                f"завершившегося run {event.run_id} (artifact недоступен); "
                "полагаемся на cached reject/unavailable и run-history",
                file=sys.stderr,
            )

    history_runs = list_workflow_runs(
        gh, args.repo, MERGER_WORKFLOW_FILE, max_runs=args.run_history
    )
    history = RunHistory(
        gh, args.repo, history_runs, limit=args.run_history
    )

    channel_ids = sorted(channels)
    if args.limit > 0:
        channel_ids = channel_ids[: args.limit]
    decisions: list[Decision] = []
    chosen: Decision | None = None
    for channel_id in channel_ids:
        decision = evaluate_channel(
            gh,
            channels[channel_id],
            reviewer_app_id=reviewer_app_id,
            manage_app_id=manage_app_id,
            pause_value=pause_value,
            history=history,
            exclude_head_sha=plan["exclude_head_sha"],
        )
        decisions.append(decision)
        if decision.dispatch and chosen is None:
            chosen = decision
            if mode == "apply":
                break
    plan["decisions"] = [decision.as_dict() for decision in decisions]
    plan["ready"] = [
        decision.channel_id for decision in decisions if decision.dispatch
    ]

    if chosen is None or mode != "apply":
        emit()
        return 0

    before = set()
    for run in list_workflow_runs(gh, args.repo, MERGER_WORKFLOW_FILE, max_runs=10):
        before.add(_run_int_id(run))
    dispatched = dispatch_merger(gh, args.repo, chosen)
    plan["dispatched"] = dispatched
    if dispatched.get("dispatched") and args.wait:
        plan["waited"] = wait_for_merger_run(
            gh,
            args.repo,
            previous_run_ids=before,
            timeout=args.wait_timeout,
            poll=args.poll_interval,
            sleep=sleep,
            clock=clock,
        )
    emit()
    return 0 if dispatched.get("dispatched") else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", default=str(DEFAULT_MANIFEST))
    parser.add_argument("--repo", default=MANAGE_REPO)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="только план (default для workflow_dispatch)",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="реальный dispatch (default для workflow_run event)",
    )
    parser.add_argument("--limit", type=int, default=0, help="максимум каналов для оценки (0 = все)")
    parser.add_argument("--run-history", type=int, default=DEFAULT_RUN_HISTORY)
    parser.add_argument("--reviewer-app-id", default="")
    parser.add_argument("--manage-app-id", default="")
    parser.add_argument("--merger-operator", default="")
    parser.add_argument("--dispatch-actor", default="")
    parser.add_argument("--pause-value", default=None)
    parser.add_argument("--event-name", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    parser.add_argument("--event-path", default=os.environ.get("GITHUB_EVENT_PATH", ""))
    parser.add_argument("--wait", dest="wait", action="store_true")
    parser.add_argument("--no-wait", dest="wait", action="store_false")
    parser.set_defaults(wait=False)
    parser.add_argument("--wait-timeout", type=float, default=DEFAULT_WAIT_TIMEOUT)
    parser.add_argument("--poll-interval", type=float, default=DEFAULT_POLL_INTERVAL)
    parser.add_argument("--out", default="", help="JSON plan/result path")
    return parser


def main(
    argv: list[str] | None = None,
    *,
    gh: Any = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    args = build_parser().parse_args(argv)
    try:
        event = read_event(args.event_name, args.event_path)
        mode = resolve_mode(
            event_name=event.name,
            dry_run=args.dry_run,
            apply=args.apply,
        )
    except MergeTrainError as exc:
        print(f"merge_train: {exc}", file=sys.stderr)
        return 2
    if gh is None:
        token = os.environ.get("GH_TOKEN", "").strip()
        if not token:
            print("merge_train: GH_TOKEN не задан", file=sys.stderr)
            return 2
        gh = GitHub(token=token)
    try:
        return run_train(gh, args, event, mode, sleep=sleep, clock=clock)
    except (MergeTrainError, mdm.ManualDevMergeError, GitHubError) as exc:
        print(f"merge_train: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 -- unexpected error is fail-closed
        print(
            f"merge_train: ошибка: {type(exc).__name__}: {str(exc)[:400]}",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
