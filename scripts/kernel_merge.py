#!/usr/bin/env python3
"""Доверенный merge kernel PR (core) после независимого AI-review.

Зачем: PR в harness-core, задевающий kernel-пути (guard/verify/publish/...),
не может мержиться ворком агента и раньше требовал ручного approve владельца.
Этот процесс — доверенный мерджер: живёт в репозитории доверенных настроек,
куда у ворка агента нет пути.

Гейты (все обязательны, fail-closed):

1. review: на head SHA PR есть check run ``meta-review`` с conclusion
   ``success``, созданный строго App независимого ревьюера (``--review-app-id``;
   чужой/анонимный check run вердиктом не считается, ``--review-app-id`` не
   может совпадать с ``--manage-app-id``);
2. PR идёт из ветки ``harness/issue-*`` того же репозитория, base = ``main``,
   mergeable (пытаемся rebase один раз при конфликте);
3. commit statuses ``harness/verify`` и ``external/verify`` = success на head
   SHA (полный paginated список, creator из явного allowlist) + нативный check
   (по умолчанию ``test``) = success от allowlisted CI App (по умолчанию
   GitHub Actions);
   отдельный строгий сценарий target-register (ветка
   ``harness/target-register/<alias>``) создаётся вне publish и вместо этих
   artifact-статусов требует native ``test`` + независимый meta-review +
   ровно один файл ``targets/<alias>.yml``; обычные kernel PR это не ослабляет;
4. kill switches ``HARNESS_META_EDIT_PAUSE`` и ``HARNESS_PAUSED`` не включены
   (в репозитории настроек И в целевом репозитории; fail-closed на ошибке
   чтения);
5. PR не трогает immune-пути ``manage-settings/`` и ``verify/`` (defense in
   depth: kernel-PR физически не может изменить доверенный слой).

Multi-file PR разрешены: kernel-правки по определению многофайловые. После
rebase head SHA всегда новый, поэтому merger ВСЕГДА dispatch'ит ``meta-review``
в fah-verify (``repository_dispatch``, payload ``repo``/``pr``/``head_sha``) и
ждёт свежий check run ``meta-review`` на новом head
(``--review-wait-seconds``, default 20 минут); fingerprint diff остаётся
диагностикой, а не авторизацией. success от reviewer App → merge продолжается;
failure/reject/timeout или недоступный dispatch (403/404) → merge отклоняется
с комментарием (fail-closed).

Actor-гейт живёт в workflow (manual — только ``HARNESS_OPERATOR``, automatic —
``free-autonomy-harness-bot[bot]``), как в harness-edit-merge.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gh import GitHub, GitHubError  # noqa: E402
from harness_edit_merge import (  # noqa: E402
    HarnessEditMergeError,
    _pr_changed_files_count,
    changed_files,
    check_pr_scope,
    comment_on_pr,
    diff_fingerprint,
    looks_like_conflict,
    merge_pr,
    normalize_path,
    pause_state,
    rebase_pr,
    review_verdict,
)

KernelMergeError = HarnessEditMergeError

DEFAULT_REPO = "free-autonomy-harness/harness-core"
# M-02-стиль: target repo — deny by default, только harness-core.
ALLOWED_REPOS = frozenset({DEFAULT_REPO})
# Ветки, которые harness создаёт под задачи: harness/issue-<N>,
# harness/issue-<N>-<run_id>, harness/issue-<N>-continue.
BRANCH_RE = re.compile(r"^harness/issue-\d+(-[A-Za-z0-9_.-]+)*$")
# Автоматическая регистрация target'а — отдельный узкий сценарий: ровно один
# манифест targets/<alias>.yml. Такие PR создаются core/target-register вне
# publish, поэтому у них нет artifact-статусов harness/verify+external/verify;
# вместо них обязательны native test, независимый meta-review и строгий scope.
TARGET_REGISTER_BRANCH_RE = re.compile(r"^harness/target-register/([a-z0-9-]+)$")

CHECK_NAME = "meta-review"
PAUSE_VARIABLE = "HARNESS_META_EDIT_PAUSE"
HARD_PAUSE_VARIABLE = "HARNESS_PAUSED"
REQUIRED_STATUSES = ("harness/verify", "external/verify")
DEFAULT_NATIVE_CHECK = "test"
# GitHub Actions App ID: единственный допустимый автор native check run.
GITHUB_ACTIONS_APP_ID = 15368
DEFAULT_NATIVE_APP_ID = GITHUB_ACTIONS_APP_ID
# Commit statuses не несут App ID, только creator (user/bot). Поэтому
# allowlist задаётся явно (login или числовой creator id), а не «любой App,
# кроме reviewer/merger». Дефолт — GitHub Actions bot; деплой может расширить
# список через --status-creator-allowlist / переменную workflow.
DEFAULT_STATUS_CREATOR_ALLOWLIST = ("github-actions[bot]", "41898282")
DEFAULT_VERIFY_REPO = "free-autonomy-harness/fah-verify"
VERIFY_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
# Ожидание свежего meta-review на новом head после rebase (секунд).
DEFAULT_REVIEW_WAIT_SECONDS = 1200.0
DEFAULT_REVIEW_POLL_SECONDS = 15.0
# Ожидание зелёных гейтов до первого merge (секунд); workflow timeout
# обязан покрывать худший путь: gates + review + gates после rebase.
DEFAULT_GATES_WAIT_SECONDS = 2400.0

# Финализация queue-issue после успешного kernel merge. Метки terminal-состояния
# снимаем явно: `Closes` в PR закрывает issue, но не приводит его label-состояние
# к `harness:done`.
DONE_ISSUE_LABEL = "harness:done"
STALE_ISSUE_LABELS = (
    "harness:needs-approval",
    "harness:active",
    "harness:task",
    "harness:continue",
    "harness:dry-run",
    "harness:failed",
)

# Immune-пути (репозитории доверенного слоя): kernel PR не должен их трогать.
IMMUNE_PATH_EXACT = frozenset({"manage-settings", "verify"})
IMMUNE_PATH_PREFIXES = ("manage-settings/", "verify/")

MAX_CHECK_RUN_PAGES = 50
MAX_STATUS_PAGES = 50
MERGEABLE_POLL_SECONDS = 2.0
MERGEABLE_WAIT_SECONDS = 30.0


# --------------------------------------------------------------------- files
def check_immune_paths(files: list[str]) -> None:
    """Гейт: PR не трогает immune-пути (manage-settings/, verify/)."""
    if not files:
        raise KernelMergeError("PR пустой — нечего мержить")
    offenders: list[str] = []
    for name in files:
        norm = normalize_path(name)
        lowered = norm.lower()
        if lowered in IMMUNE_PATH_EXACT or any(
            lowered.startswith(prefix) for prefix in IMMUNE_PATH_PREFIXES
        ):
            offenders.append(norm)
    if offenders:
        raise KernelMergeError(
            "PR затрагивает immune-пути (manage-settings/verify): "
            + ", ".join(sorted(offenders))
            + " — merge запрещён"
        )


def _validate_branch_ref(ref: str) -> str:
    """Полная проверка ref по правилам ``git check-ref-format``."""
    value = str(ref or "")
    if (
        not value
        or value == "@"
        or value.startswith(("-", "/", "."))
        or value.endswith(("/", "."))
        or ".." in value
        or "@{" in value
        or "//" in value
    ):
        raise KernelMergeError(f"небезопасное имя ветки {ref!r} — merge запрещён")
    for component in value.split("/"):
        if not component or component.startswith(".") or component.endswith(".lock"):
            raise KernelMergeError(f"небезопасное имя ветки {ref!r} — merge запрещён")
    return value


def check_branch(pr: dict[str, Any]) -> str:
    head = pr.get("head") or {}
    ref = str(head.get("ref") or "")
    if not BRANCH_RE.fullmatch(ref) and not TARGET_REGISTER_BRANCH_RE.fullmatch(ref):
        raise KernelMergeError(
            f"ветка {ref!r} не похожа на harness/issue-* или "
            "harness/target-register/<alias> — merge запрещён"
        )
    return _validate_branch_ref(ref)


def target_register_alias(pr: dict[str, Any]) -> str | None:
    """Alias автоматически регистрируемого target'а (None для обычного kernel PR)."""
    ref = str((pr.get("head") or {}).get("ref") or "")
    match = TARGET_REGISTER_BRANCH_RE.fullmatch(ref)
    return match.group(1) if match else None


def check_target_register_files(files: list[str], alias: str) -> None:
    """Target-register PR меняет ровно один ожидаемый манифест, не произвольный код."""
    expected = f"targets/{alias}.yml"
    if len(files) != 1 or normalize_path(files[0]) != expected:
        raise KernelMergeError(
            f"target-register {alias!r} должен менять ровно {expected!r}; "
            f"фактически: {', '.join(files) or 'пусто'} — merge запрещён"
        )


# -------------------------------------------------------------------- status
def latest_statuses(gh: Any, repo: str, sha: str) -> dict[str, dict[str, Any]]:
    """Все commit statuses для SHA (пагинация) → новейший на каждый context.

    Combined status endpoint не гарантирует полный список на больших SHA,
    поэтому читаем paginated ``/statuses`` (per_page=100) до конца и только
    потом выбираем новейший status каждого context по ``created_at``/``id``.
    """
    latest: dict[str, dict[str, Any]] = {}
    page = 1
    while True:
        data = gh.get(
            f"/repos/{repo}/commits/{sha}/statuses?per_page=100&page={page}"
        ) or []
        if not isinstance(data, list):
            raise KernelMergeError("GitHub вернул неожиданный payload commit statuses")
        for item in data:
            if not isinstance(item, dict):
                continue
            context = str(item.get("context") or "")
            if not context:
                continue
            created = str(item.get("created_at") or "")
            try:
                item_id = int(item.get("id") or 0)
            except (TypeError, ValueError):
                item_id = 0
            current = latest.get(context)
            if current is None:
                latest[context] = item
                continue
            try:
                current_id = int(current.get("id") or 0)
            except (TypeError, ValueError):
                current_id = 0
            current_key = (str(current.get("created_at") or ""), current_id)
            if current_key <= (created, item_id):
                latest[context] = item
        if len(data) < 100:
            break
        page += 1
        if page > MAX_STATUS_PAGES:
            raise KernelMergeError("слишком много страниц commit statuses — merge запрещён")
    return latest


def latest_check_run(gh: Any, repo: str, sha: str, name: str) -> dict[str, Any] | None:
    """Самый поздний check run с данным именем на SHA (или None)."""
    runs: list[dict[str, Any]] = []
    page = 1
    query = urllib.parse.quote(name, safe="")
    while True:
        data = gh.get(
            f"/repos/{repo}/commits/{sha}/check-runs"
            f"?check_name={query}&per_page=100&page={page}"
        ) or {}
        if not isinstance(data, dict):
            raise KernelMergeError("GitHub вернул неожиданный payload check runs")
        page_runs = data.get("check_runs") or []
        if not isinstance(page_runs, list):
            raise KernelMergeError("GitHub вернул неожиданный payload check runs")
        runs.extend(run for run in page_runs if isinstance(run, dict))
        if len(page_runs) < 100:
            break
        page += 1
        if page > MAX_CHECK_RUN_PAGES:
            raise KernelMergeError("слишком много страниц check runs — merge запрещён")
    if not runs:
        return None
    return max(runs, key=lambda run: int(run.get("id") or 0))


# -------------------------------------------------------------------- gates
def _app_id(run: dict[str, Any]) -> int:
    try:
        return int((run.get("app") or {}).get("id") or 0)
    except (TypeError, ValueError):
        return 0


def _status_creator_allowed(
    item: dict[str, Any], allowlist: tuple[str, ...]
) -> tuple[bool, str]:
    """Creator commit status входит в явный allowlist (login или numeric id)."""
    creator = item.get("creator")
    if not isinstance(creator, dict):
        return False, "creator отсутствует"
    login = str(creator.get("login") or "")
    creator_id = str(creator.get("id") or "")
    for allowed in allowlist:
        if allowed.casefold() == login.casefold() or allowed == creator_id:
            return True, login or creator_id
    return False, login or creator_id or "unknown"


def evaluate_gates(
    gh: Any,
    repo: str,
    head_sha: str,
    *,
    review_app_id: int,
    native_check: str,
    native_app_id: int = DEFAULT_NATIVE_APP_ID,
    status_creator_allowlist: tuple[str, ...] = DEFAULT_STATUS_CREATOR_ALLOWLIST,
    require_verify_statuses: bool = True,
) -> tuple[bool, str, dict[str, Any], bool]:
    """Один проход по гейтам (a)+(c).

    Возвращает (ok, reason, details, terminal). ``terminal`` — неуспех, который
    не исправится ожиданием (status/check явно failure): ждать дальше смысла
    нет, нужен человек.
    """
    if native_app_id <= 0:
        raise KernelMergeError("native App ID должен быть положительным")
    if not status_creator_allowlist:
        raise KernelMergeError(
            "allowlist создателей commit statuses пуст — provenance не проверить"
        )
    details: dict[str, Any] = {}
    pending: list[str] = []
    failed: list[str] = []

    if require_verify_statuses:
        statuses = latest_statuses(gh, repo, head_sha)
        for context in REQUIRED_STATUSES:
            item = statuses.get(context) or {}
            state = str(item.get("state") or "missing")
            details[f"status:{context}"] = state
            if not item:
                pending.append(f"{context}=missing")
                continue
            creator_ok, creator = _status_creator_allowed(
                item, status_creator_allowlist
            )
            details[f"status:{context}:creator"] = creator
            if not creator_ok:
                failed.append(
                    f"{context}: creator {creator!r} не входит в allowlist "
                    f"({', '.join(status_creator_allowlist)})"
                )
                continue
            if state == "success":
                continue
            if state in ("failure", "error"):
                failed.append(f"{context}={state}")
            else:
                pending.append(f"{context}={state}")
    else:
        for context in REQUIRED_STATUSES:
            details[f"status:{context}"] = "not-required:strict-target-register"

    run = latest_check_run(gh, repo, head_sha, native_check)
    if run is None:
        details[f"check:{native_check}"] = "missing"
        pending.append(f"check {native_check!r} отсутствует")
    else:
        app_id = _app_id(run)
        status = str(run.get("status") or "")
        conclusion = str(run.get("conclusion") or "")
        details[f"check:{native_check}"] = f"{status}/{conclusion or '-'}"
        details[f"check:{native_check}:app"] = app_id
        if app_id != native_app_id:
            failed.append(
                f"check {native_check!r}: App {app_id or 'missing'} не входит "
                f"в allowlist нативного CI ({native_app_id})"
            )
        elif status != "completed":
            pending.append(f"check {native_check!r} не завершён ({status})")
        elif conclusion != "success":
            failed.append(f"check {native_check!r}={conclusion or 'none'}")

    review_ok, review_reason, review_run = review_verdict(
        gh, repo, head_sha, check_name=CHECK_NAME, expected_app_id=review_app_id
    )
    details[f"check:{CHECK_NAME}"] = review_reason
    if review_ok:
        pass
    elif review_run and str((review_run or {}).get("status") or "") == "completed":
        # Ревьюер завершил проверку неуспехом — ждать дальше нечего.
        failed.append(f"{CHECK_NAME}: {review_reason}")
    else:
        pending.append(f"{CHECK_NAME}: {review_reason}")

    if failed:
        return False, "; ".join(failed), details, True
    if pending:
        return False, "; ".join(pending), details, False
    return True, "все гейты зелёные", details, False


def wait_for_gates(
    gh: Any,
    repo: str,
    head_sha: str,
    *,
    review_app_id: int,
    native_check: str,
    timeout: float,
    poll: float,
    native_app_id: int = DEFAULT_NATIVE_APP_ID,
    status_creator_allowlist: tuple[str, ...] = DEFAULT_STATUS_CREATOR_ALLOWLIST,
    require_verify_statuses: bool = True,
) -> tuple[bool, str, dict[str, Any]]:
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        ok, reason, details, terminal = evaluate_gates(
            gh,
            repo,
            head_sha,
            review_app_id=review_app_id,
            native_check=native_check,
            native_app_id=native_app_id,
            status_creator_allowlist=status_creator_allowlist,
            require_verify_statuses=require_verify_statuses,
        )
        if ok or terminal:
            return ok, reason, details
        if time.monotonic() >= deadline:
            return False, f"таймаут ожидания гейтов ({int(timeout)}с): {reason}", details
        time.sleep(max(0.2, poll))


def _validate_repo_slug(raw: str) -> str:
    """owner/repo без path-traversal сегментов (``.``/``..``/``...``)."""
    value = str(raw or "")
    if not VERIFY_REPO_RE.fullmatch(value):
        raise KernelMergeError(
            f"некорректный репозиторий {raw!r} (ожидается owner/repo)"
        )
    for segment in value.split("/"):
        if segment in (".", "..") or ".." in segment or segment.startswith("."):
            raise KernelMergeError(
                f"небезопасный сегмент репозитория в {raw!r}"
            )
    return value


def dispatch_meta_review(
    gh: Any,
    verify_repo: str,
    repo: str,
    pr_number: int,
    head_sha: str,
) -> None:
    """Запросить свежий meta-review в fah-verify (repository_dispatch).

    Событие ``meta-review`` с client_payload ``repo``/``pr``/``head_sha``.
    Любая ошибка (403/404 — нет прав/репо недоступно, сеть) — KernelMergeError:
    вызывающий обязан fail-closed отклонить merge с понятным комментарием.
    """
    _validate_repo_slug(verify_repo)
    if not head_sha:
        raise KernelMergeError("dispatch meta-review: пустой head SHA — merge запрещён")
    payload = {
        "event_type": CHECK_NAME,
        "client_payload": {
            "repo": repo,
            "pr": int(pr_number),
            "head_sha": head_sha,
        },
    }
    try:
        gh.post(f"/repos/{verify_repo}/dispatches", payload)
    except GitHubError as exc:
        raise KernelMergeError(
            f"dispatch meta-review в {verify_repo} не удался (GitHub {exc.status}): "
            f"{str(exc.body)[:200]} — reviewer недоступен, merge запрещён (fail-closed)"
        ) from exc
    except Exception as exc:  # noqa: BLE001 — fail-closed при любой ошибке транспорта
        raise KernelMergeError(
            f"dispatch meta-review в {verify_repo} не удался "
            f"({type(exc).__name__}: {str(exc)[:200]}) — reviewer недоступен, "
            "merge запрещён (fail-closed)"
        ) from exc


def wait_for_review(
    gh: Any,
    repo: str,
    head_sha: str,
    *,
    review_app_id: int,
    timeout: float,
    poll: float,
) -> tuple[bool, str, dict[str, Any]]:
    """Ждать свежий check run ``meta-review`` reviewer App на ``head_sha``.

    Терминальные состояния: success → ok; completed с любым другим conclusion →
    неуспех; timeout → неуспех. Пока reviewer не завершил проверку — ждём.
    """
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        ok, reason, run = review_verdict(
            gh, repo, head_sha, check_name=CHECK_NAME, expected_app_id=review_app_id
        )
        if ok:
            return True, reason, run
        if isinstance(run, dict) and str(run.get("status") or "") == "completed":
            # Ревьюер завершил проверку неуспехом — ждать дальше нечего.
            return False, reason, run
        if time.monotonic() >= deadline:
            return False, f"таймаут ожидания meta-review ({int(timeout)}с): {reason}", run
        time.sleep(max(0.2, poll))


def kernel_pause_state(
    gh: Any,
    repo: str,
    *,
    pause_value: str | None,
    paused_value: str | None,
) -> tuple[bool, str]:
    """Оба kill switch'а; любой «true» (или неизвестное состояние) = пауза."""
    paused = False
    sources: list[str] = []
    for variable, explicit in (
        (PAUSE_VARIABLE, pause_value),
        (HARD_PAUSE_VARIABLE, paused_value),
    ):
        current, description = pause_state(
            gh, repo, variable=variable, explicit_value=explicit
        )
        sources.append(description)
        paused = paused or current
    return paused, "; ".join(sources)


def wait_until_mergeable(gh: Any, repo: str, pr_number: int) -> dict[str, Any]:
    """Дождаться вычисления mergeable (GitHub считает его лениво)."""
    deadline = time.monotonic() + MERGEABLE_WAIT_SECONDS
    pr: dict[str, Any] = {}
    while True:
        pr = gh.get(f"/repos/{repo}/pulls/{pr_number}") or {}
        if not isinstance(pr, dict):
            raise KernelMergeError(f"GitHub вернул неожиданный payload PR #{pr_number}")
        if pr.get("mergeable") is not None:
            return pr
        if time.monotonic() >= deadline:
            return pr
        time.sleep(MERGEABLE_POLL_SECONDS)


# --------------------------------------------------------------- issue final
TASK_ISSUE_LABEL = "harness:task"
_CLOSING_REF_RE = re.compile(
    r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+"
    r"(?:https?://[^\s]+/issues/|#)(\d+)\b"
)


def _closing_issue_refs(text: str) -> set[int]:
    """Номера issue из closing-ссылок: ``Closes #5`` и ``Closes <url>/issues/5``."""
    return {int(match.group(1)) for match in _CLOSING_REF_RE.finditer(str(text or ""))}


def validate_issue_for_finalization(
    gh: Any,
    repo: str,
    issue_number: int,
    *,
    pr_number: int,
) -> tuple[bool, list[str]]:
    """Проверить issue перед мутациями: открыт, ``harness:task``, связан с PR.

    Возвращает (valid, problems). Любая проблема — только warning: issue не
    трогается (никаких comment/labels/close), чтобы не финализировать чужую
    или уже закрытую задачу.
    """
    problems: list[str] = []
    try:
        issue = gh.get(f"/repos/{repo}/issues/{issue_number}") or {}
    except Exception as exc:  # noqa: BLE001 — validation fail-closed
        return False, [f"cannot read issue #{issue_number}: {exc}"]
    if not isinstance(issue, dict):
        return False, [f"issue #{issue_number}: неожиданный payload"]
    state = str(issue.get("state") or "").lower()
    if state != "open":
        problems.append(f"issue #{issue_number} не открыт (state={state or 'missing'})")
    labels = {
        str(item.get("name") or "")
        for item in issue.get("labels") or []
        if isinstance(item, dict)
    }
    if TASK_ISSUE_LABEL not in labels:
        problems.append(f"issue #{issue_number} без label {TASK_ISSUE_LABEL!r}")
    try:
        pr = gh.get(f"/repos/{repo}/pulls/{pr_number}") or {}
    except Exception as exc:  # noqa: BLE001
        problems.append(f"cannot read PR #{pr_number}: {exc}")
        pr = {}
    if not isinstance(pr, dict):
        problems.append(f"PR #{pr_number}: неожиданный payload")
        pr = {}
    text = "\n".join(
        [str(pr.get("title") or ""), str(pr.get("body") or "")]
    )
    if issue_number not in _closing_issue_refs(text):
        problems.append(
            f"PR #{pr_number} не связан с issue #{issue_number} "
            "(нет closing-ссылки Closes/Fixes/Resolves)"
        )
    return not problems, problems


def _issue_comment_body(
    *, repo: str, pr_number: int, issue_number: int, merge_sha: str
) -> str:
    """Итоговый комментарий queue-issue со ссылкой на merge."""
    merge_url = f"https://github.com/{repo}/pull/{pr_number}"
    sha_line = f"- Merge SHA: `{merge_sha}`\n" if merge_sha else ""
    return "\n".join(
        [
            "## Harness: kernel PR смержен",
            "",
            f"- Issue: `{repo}#{issue_number}`",
            f"- PR: {merge_url}",
            sha_line.rstrip(),
            "",
            "Kernel PR прошёл независимый AI-review и все гейты доверенного merger'а.",
            "",
        ]
    )


def _remove_label(gh: Any, repo: str, number: int, label: str) -> None:
    """Снять issue-label; на GitHub 5xx используем PATCH списка labels.

    GitHub иногда отдаёт 500 на DELETE label с ':' в имени. Fallback повторяет
    живой fix из core (`scripts/common.py`): перечитываем issue и PATCH'им список
    labels без снимаемой метки. Ошибки 4xx не скрываем.
    """
    quoted = urllib.parse.quote(label, safe="")
    try:
        gh.delete(f"/repos/{repo}/issues/{number}/labels/{quoted}")
        return
    except GitHubError as exc:
        if exc.status == 404:
            return
        if exc.status < 500:
            raise
    issue = gh.get(f"/repos/{repo}/issues/{number}") or {}
    if not isinstance(issue, dict):
        raise KernelMergeError(f"GitHub вернул неожиданный payload issue #{number}")
    labels = [
        item["name"]
        for item in (issue.get("labels") or [])
        if isinstance(item, dict) and item.get("name") != label
    ]
    gh.patch(f"/repos/{repo}/issues/{number}", {"labels": labels})


def finalize_issue(
    gh: Any,
    repo: str,
    issue_number: int,
    *,
    pr_number: int,
    merge_sha: str = "",
) -> dict[str, Any]:
    """Финализировать queue-issue после merge; ошибки не отменяют merge.

    Каждая операция best-effort: comment/labels/close не должны превращать уже
    состоявшийся merge в неуспешный процесс. Все ошибки возвращаются warning'ами
    и печатаются в stderr.
    """
    result: dict[str, Any] = {
        "issue": issue_number,
        "issue_repo": repo,
        "validated": False,
        "commented": False,
        "labeled": False,
        "closed": False,
        "warnings": [],
    }
    warnings: list[str] = result["warnings"]

    valid, problems = validate_issue_for_finalization(
        gh, repo, issue_number, pr_number=pr_number
    )
    if not valid:
        warning = (
            f"issue #{issue_number} не финализирован: " + "; ".join(problems)
        )
        warnings.append(warning)
        print(f"kernel_merge: warning: {warning}", file=sys.stderr)
        return result
    result["validated"] = True

    try:
        gh.post(
            f"/repos/{repo}/issues/{issue_number}/comments",
            {
                "body": _issue_comment_body(
                    repo=repo,
                    pr_number=pr_number,
                    issue_number=issue_number,
                    merge_sha=merge_sha,
                )
            },
        )
        result["commented"] = True
    except Exception as exc:  # noqa: BLE001 — merge уже состоялся
        warning = f"cannot comment issue #{issue_number}: {exc}"
        warnings.append(warning)
        print(f"kernel_merge: warning: {warning}", file=sys.stderr)

    try:
        gh.post(
            f"/repos/{repo}/issues/{issue_number}/labels",
            {"labels": [DONE_ISSUE_LABEL]},
        )
        result["labeled"] = True
    except Exception as exc:  # noqa: BLE001 — merge уже состоялся
        warning = f"cannot add label {DONE_ISSUE_LABEL!r} to issue #{issue_number}: {exc}"
        warnings.append(warning)
        print(f"kernel_merge: warning: {warning}", file=sys.stderr)

    for label in STALE_ISSUE_LABELS:
        try:
            _remove_label(gh, repo, issue_number, label)
        except Exception as exc:  # noqa: BLE001 — merge уже состоялся
            warning = f"cannot remove label {label!r} from issue #{issue_number}: {exc}"
            warnings.append(warning)
            print(f"kernel_merge: warning: {warning}", file=sys.stderr)

    try:
        issue = gh.get(f"/repos/{repo}/issues/{issue_number}") or {}
        if not isinstance(issue, dict):
            raise KernelMergeError(
                f"GitHub вернул неожиданный payload issue #{issue_number}"
            )
        if str(issue.get("state") or "").lower() == "open":
            gh.patch(
                f"/repos/{repo}/issues/{issue_number}",
                {"state": "closed", "state_reason": "completed"},
            )
            result["closed"] = True
        else:
            result["closed"] = True
    except Exception as exc:  # noqa: BLE001 — merge уже состоялся
        warning = f"cannot close issue #{issue_number}: {exc}"
        warnings.append(warning)
        print(f"kernel_merge: warning: {warning}", file=sys.stderr)

    return result


# -------------------------------------------------------------------- merge
def merge_kernel_pr(
    gh: Any,
    repo: str,
    pr_number: int,
    *,
    head_sha_hint: str = "",
    review_app_id: int,
    method: str = "squash",
    title: str = "",
    message: str = "",
    pause_value: str | None = None,
    paused_value: str | None = None,
    native_check: str = DEFAULT_NATIVE_CHECK,
    native_app_id: int = DEFAULT_NATIVE_APP_ID,
    status_creator_allowlist: tuple[str, ...] = DEFAULT_STATUS_CREATOR_ALLOWLIST,
    wait_seconds: float = DEFAULT_GATES_WAIT_SECONDS,
    poll_interval: float = 15.0,
    issue_number: int = 0,
    notes: list[str] | None = None,
    verify_repo: str = DEFAULT_VERIFY_REPO,
    review_wait_seconds: float = DEFAULT_REVIEW_WAIT_SECONDS,
    review_poll_seconds: float = DEFAULT_REVIEW_POLL_SECONDS,
) -> dict[str, Any]:
    """Проверить все гейты и (если всё зелёное) слить kernel PR."""
    result: dict[str, Any] = {
        "mode": "kernel-merge",
        "repo": repo,
        "pr": pr_number,
        "merged": False,
        "paused": False,
        "rebase_attempted": False,
    }
    pr = gh.get(f"/repos/{repo}/pulls/{pr_number}") or {}
    if not isinstance(pr, dict):
        raise KernelMergeError(f"GitHub вернул неожиданный payload PR #{pr_number}")

    state = str(pr.get("state") or "")
    if pr.get("merged") or (state == "closed" and pr.get("merged_at")):
        result["merged"] = True
        result["already_merged"] = True
        result["reason"] = "PR уже смержен"
        return result
    if state != "open":
        raise KernelMergeError(f"PR не открыт (state={state}) — merge запрещён")

    head = pr.get("head") or {}
    head_sha = str(head.get("sha") or "")
    result["head_sha"] = head_sha
    if not head_sha:
        raise KernelMergeError("у PR нет head SHA")
    if head_sha_hint and head_sha_hint != head_sha:
        raise KernelMergeError(
            f"stale dispatch: ожидался head {head_sha_hint[:12]}, "
            f"фактический {head_sha[:12]} — merge запрещён"
        )

    # Гейт (d): kill switches — первыми, они останавливают merge при любых
    # остальных зелёных гейтах.
    paused, pause_source = kernel_pause_state(
        gh, repo, pause_value=pause_value, paused_value=paused_value
    )
    result["pause_source"] = pause_source
    result["paused"] = paused
    if paused:
        result["reason"] = f"kill switch: {pause_source}"
        comment_on_pr(gh, repo, pr_number, _comment_body(result["reason"], repo=repo, pr_number=pr_number))
        return result

    # Гейт (b): ветка / base / чужой репозиторий.
    check_pr_scope(pr, repo)
    result["branch"] = check_branch(pr)
    register_alias = target_register_alias(pr)
    if register_alias:
        result["mode"] = "target-register-merge"
        result["target_alias"] = register_alias

    # Гейт (e): immune-пути; для target-register — ещё строже, один manifest.
    files = changed_files(gh, repo, pr_number, expected_count=_pr_changed_files_count(pr))
    file_names = [str(item.get("filename") or "") for item in files]
    result["files"] = file_names
    check_immune_paths(file_names)
    if register_alias:
        check_target_register_files(file_names, register_alias)
    fingerprint = diff_fingerprint(files)

    # Обычный kernel: harness/verify+external/verify+native CI+meta-review.
    # Target-register вне publish: native CI+meta-review+строгий однофайловый scope.
    ok, reason, details = wait_for_gates(
        gh,
        repo,
        head_sha,
        review_app_id=review_app_id,
        native_check=native_check,
        native_app_id=native_app_id,
        status_creator_allowlist=status_creator_allowlist,
        timeout=wait_seconds,
        poll=poll_interval,
        require_verify_statuses=not register_alias,
    )
    result["gates"] = details
    if not ok:
        result["reason"] = reason
        comment_on_pr(gh, repo, pr_number, _comment_body(reason, repo=repo, pr_number=pr_number))
        return result

    # Свежий kill switch непосредственно перед merge (TOCTOU).
    paused, pause_source = kernel_pause_state(
        gh, repo, pause_value=pause_value, paused_value=paused_value
    )
    result["pause_source"] = pause_source
    if paused:
        result["paused"] = True
        result["reason"] = f"kill switch включился перед merge: {pause_source}"
        comment_on_pr(gh, repo, pr_number, _comment_body(result["reason"], repo=repo, pr_number=pr_number))
        return result

    pr = wait_until_mergeable(gh, repo, pr_number)
    mergeable_state = str(pr.get("mergeable_state") or "")
    result["mergeable_state"] = mergeable_state

    # wait_until_mergeable может занять до MERGEABLE_WAIT_SECONDS: kill switch
    # перечитывается ещё раз непосредственно перед merge.
    paused, pause_source = kernel_pause_state(
        gh, repo, pause_value=pause_value, paused_value=paused_value
    )
    result["pause_source"] = pause_source
    if paused:
        result["paused"] = True
        result["reason"] = f"kill switch включился перед merge: {pause_source}"
        comment_on_pr(gh, repo, pr_number, _comment_body(result["reason"], repo=repo, pr_number=pr_number))
        return result

    data: dict[str, Any] = {}
    if mergeable_state not in ("dirty",):
        data = merge_pr(
            gh, repo, pr_number, head_sha=head_sha, method=method,
            title=title, message=message,
        )

    if not data.get("merged"):
        conflict_like = (not data) or looks_like_conflict(str(data.get("message") or ""))
        if conflict_like:
            # Конфликт с main: один rebase-retry, затем полный перезапуск гейтов.
            result["rebase_attempted"] = True
            if data:
                result["merge_message"] = str(data.get("message") or "")
            rebased = rebase_pr(gh, repo, pr_number, head_sha, notes=notes)
            if not rebased:
                result["reason"] = "конфликт с main, rebase (update-branch) не помог"
                comment_on_pr(gh, repo, pr_number, _comment_body(result["reason"], repo=repo, pr_number=pr_number))
                return result
            pr_after = gh.get(f"/repos/{repo}/pulls/{pr_number}") or {}
            check_pr_scope(pr_after, repo)
            check_branch(pr_after)
            register_alias_after = target_register_alias(pr_after)
            if register_alias_after != register_alias:
                raise KernelMergeError("после rebase изменился тип/alias target-register PR")
            head_after = str((pr_after.get("head") or {}).get("sha") or "")
            if not head_after:
                result["reason"] = "после rebase у PR нет head SHA"
                return result
            files_after = changed_files(
                gh, repo, pr_number, expected_count=_pr_changed_files_count(pr_after)
            )
            names_after = [str(item.get("filename") or "") for item in files_after]
            result["files"] = names_after
            check_immune_paths(names_after)
            if register_alias_after:
                check_target_register_files(names_after, register_alias_after)
            paused, pause_source = kernel_pause_state(
                gh, repo, pause_value=pause_value, paused_value=paused_value
            )
            result["pause_source"] = pause_source
            if paused:
                result["paused"] = True
                result["reason"] = f"kill switch включился после rebase: {pause_source}"
                comment_on_pr(gh, repo, pr_number, _comment_body(result["reason"], repo=repo, pr_number=pr_number))
                return result
            fingerprint_changed = diff_fingerprint(files_after) != fingerprint
            result["fingerprint_changed"] = fingerprint_changed
            # После rebase head SHA ВСЕГДА новый, а вердикт ревьюера привязан
            # к head: свежий meta-review запрашивается всегда, в том числе при
            # неизменном fingerprint (fingerprint — диагностика, не авторизация).
            try:
                dispatch_meta_review(gh, verify_repo, repo, pr_number, head_after)
            except KernelMergeError as exc:
                result["meta_review_dispatched"] = False
                result["reason"] = (
                    "после rebase не удалось запросить свежий meta-review: "
                    f"{exc}"
                )
                comment_on_pr(
                    gh, repo, pr_number,
                    _comment_body(result["reason"], repo=repo, pr_number=pr_number),
                )
                return result
            result["meta_review_dispatched"] = True
            review_ok, review_reason, _review_run = wait_for_review(
                gh,
                repo,
                head_after,
                review_app_id=review_app_id,
                timeout=review_wait_seconds,
                poll=review_poll_seconds,
            )
            if not review_ok:
                result["reason"] = (
                    f"после rebase свежий meta-review не одобрил PR: {review_reason}"
                )
                comment_on_pr(
                    gh, repo, pr_number,
                    _comment_body(result["reason"], repo=repo, pr_number=pr_number),
                )
                return result
            result["meta_review_redispatched"] = True
            ok, reason, details = wait_for_gates(
                gh,
                repo,
                head_after,
                review_app_id=review_app_id,
                native_check=native_check,
                native_app_id=native_app_id,
                status_creator_allowlist=status_creator_allowlist,
                timeout=wait_seconds,
                poll=poll_interval,
                require_verify_statuses=not register_alias_after,
            )
            result["gates"] = details
            if not ok:
                result["reason"] = f"после rebase гейты не зелёные: {reason}"
                comment_on_pr(gh, repo, pr_number, _comment_body(result["reason"], repo=repo, pr_number=pr_number))
                return result
            # Гейты после rebase тоже могут ждать долго: kill switch
            # перечитывается непосредственно перед merge.
            paused, pause_source = kernel_pause_state(
                gh, repo, pause_value=pause_value, paused_value=paused_value
            )
            result["pause_source"] = pause_source
            if paused:
                result["paused"] = True
                result["reason"] = (
                    f"kill switch включился перед merge после rebase: {pause_source}"
                )
                comment_on_pr(gh, repo, pr_number, _comment_body(result["reason"], repo=repo, pr_number=pr_number))
                return result
            result["head_sha"] = head_after
            data = merge_pr(
                gh, repo, pr_number, head_sha=head_after, method=method,
                title=title, message=message,
            )
        else:
            result["reason"] = str(data.get("message") or "GitHub не слил PR")
            comment_on_pr(gh, repo, pr_number, _comment_body(result["reason"], repo=repo, pr_number=pr_number))
            result["message"] = data.get("message")
            return result

    result["merged"] = bool(data.get("merged"))
    result["sha"] = data.get("sha")
    result["message"] = data.get("message")
    if result["merged"]:
        result["reason"] = "kernel PR слит после независимого AI-review"
        comment_on_pr(
            gh,
            repo,
            pr_number,
            _comment_body(
                "merge выполнен доверенным мерджером: независимое AI-ревью "
                "(check run `meta-review`) зелёное, все гейты пройдены",
                repo=repo,
                pr_number=pr_number,
                merged=True,
            ),
        )
        if issue_number > 0:
            try:
                issue_result = finalize_issue(
                    gh,
                    repo,
                    issue_number,
                    pr_number=pr_number,
                    merge_sha=str(result.get("sha") or ""),
                )
            except Exception as exc:  # noqa: BLE001 — merge уже состоялся
                warning = f"cannot finalize issue #{issue_number}: {exc}"
                print(f"kernel_merge: warning: {warning}", file=sys.stderr)
                issue_result = {
                    "issue": issue_number,
                    "issue_repo": repo,
                    "commented": False,
                    "labeled": False,
                    "closed": False,
                    "warnings": [warning],
                }
            result["issue"] = issue_result["issue"]
            result["issue_finalization"] = issue_result
            result["warnings"] = issue_result["warnings"]
    else:
        result["reason"] = str(data.get("message") or "GitHub не слил PR")
        comment_on_pr(gh, repo, pr_number, _comment_body(result["reason"], repo=repo, pr_number=pr_number))
    return result


def _comment_body(reason: str, *, repo: str, pr_number: int, merged: bool = False) -> str:
    verdict = "merge выполнен" if merged else "merge не выполнен"
    return "\n".join(
        [
            f"## manage / kernel-merge: {verdict}",
            "",
            f"- PR: `{repo}#{pr_number}`",
            f"- Детали: {reason}",
            "",
            "Контур: независимый AI-ревьюер (`verify / meta-review`, check run",
            "`meta-review` на head SHA) → доверенный merge (`manage / kernel-merge`).",
            "Если ревью отклонило PR или упал гейт — merge не выполняется;",
            "после rebase нужен свежий check run `meta-review` на новом head SHA.",
            "",
        ]
    )


def _parse_app_id(raw: str | None, *, flag: str) -> int:
    text = str(raw or "").strip()
    if not text:
        return 0
    try:
        value = int(text, 10)
    except ValueError as exc:
        raise KernelMergeError(f"{flag}: не число: {raw!r}") from exc
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=DEFAULT_REPO, help="owner/repo (только harness-core)")
    parser.add_argument("--pr", required=True, type=int, help="номер PR")
    parser.add_argument("--head-sha", default="", help="ожидаемый head SHA (из dispatch)")
    parser.add_argument(
        "--issue",
        type=int,
        default=0,
        help="номер queue-issue для финализации после merge (0 = не финализировать)",
    )
    parser.add_argument("--merge-method", default="squash", choices=["squash", "merge", "rebase"])
    parser.add_argument("--title", default="")
    parser.add_argument("--message", default="")
    parser.add_argument("--pause-value", default=None,
                        help="явное значение HARNESS_META_EDIT_PAUSE (vars репозитория настроек)")
    parser.add_argument("--paused-value", default=None,
                        help="явное значение HARNESS_PAUSED (vars репозитория настроек)")
    parser.add_argument("--native-check", default=DEFAULT_NATIVE_CHECK,
                        help="имя нативного check run (required native test)")
    parser.add_argument(
        "--native-app-id",
        default=str(DEFAULT_NATIVE_APP_ID),
        help="числовой GitHub App ID нативного CI (allowlist; default GitHub Actions)",
    )
    parser.add_argument(
        "--status-creator-allowlist",
        default=",".join(DEFAULT_STATUS_CREATOR_ALLOWLIST),
        help="allowlist создателей commit statuses: login или numeric id через запятую",
    )
    parser.add_argument("--wait-seconds", type=float, default=DEFAULT_GATES_WAIT_SECONDS,
                        help=f"сколько ждать зелёных гейтов (default {int(DEFAULT_GATES_WAIT_SECONDS)})")
    parser.add_argument("--poll-interval", type=float, default=15.0)
    parser.add_argument("--review-app-id", default="",
                        help="числовой GitHub App ID независимого ревьюера (verify)")
    parser.add_argument("--manage-app-id", default="",
                        help="числовой GitHub App ID мерджера (manage-settings)")
    parser.add_argument("--verify-repo", default=DEFAULT_VERIFY_REPO,
                        help=f"репозиторий ревьюера для repository_dispatch meta-review "
                             f"(default {DEFAULT_VERIFY_REPO})")
    parser.add_argument("--review-wait-seconds", type=float, default=DEFAULT_REVIEW_WAIT_SECONDS,
                        help="сколько ждать свежий meta-review после rebase "
                             f"(default {int(DEFAULT_REVIEW_WAIT_SECONDS)})")
    parser.add_argument("--review-poll-interval", type=float, default=DEFAULT_REVIEW_POLL_SECONDS,
                        help="интервал опроса check run meta-review после dispatch")
    parser.add_argument("--out", default="", help="куда писать JSON-результат")
    args = parser.parse_args(argv)

    if args.repo not in ALLOWED_REPOS:
        parser.error(
            f"repo {args.repo!r} не входит в allow-list ({', '.join(sorted(ALLOWED_REPOS))})"
        )

    try:
        review_app_id = _parse_app_id(args.review_app_id, flag="--review-app-id")
        manage_app_id = _parse_app_id(args.manage_app_id, flag="--manage-app-id")
        native_app_id = _parse_app_id(args.native_app_id, flag="--native-app-id")
    except KernelMergeError as exc:
        print(f"kernel_merge: {exc}", file=sys.stderr)
        return 1
    if review_app_id <= 0:
        print(
            "kernel_merge: --review-app-id не задан — вердикт ревьюера нельзя "
            "аутентифицировать, merge запрещён",
            file=sys.stderr,
        )
        return 1
    if manage_app_id and manage_app_id == review_app_id:
        print(
            "kernel_merge: --review-app-id совпадает с --manage-app-id — "
            "reviewer и merger должны быть разными App",
            file=sys.stderr,
        )
        return 1
    if native_app_id <= 0:
        print(
            "kernel_merge: --native-app-id должен быть положительным App ID",
            file=sys.stderr,
        )
        return 1
    if native_app_id in (review_app_id, manage_app_id):
        print(
            "kernel_merge: --native-app-id совпадает с reviewer/merger App",
            file=sys.stderr,
        )
        return 1
    status_creator_allowlist = tuple(
        item.strip()
        for item in str(args.status_creator_allowlist or "").split(",")
        if item.strip()
    )
    if not status_creator_allowlist:
        print(
            "kernel_merge: --status-creator-allowlist пуст — provenance "
            "commit statuses не проверить, merge запрещён",
            file=sys.stderr,
        )
        return 1

    token = os.environ.get("GH_TOKEN", "").strip()
    if not token:
        print("kernel_merge: env GH_TOKEN не задан", file=sys.stderr)
        return 1
    gh = GitHub(token=token)

    result: dict[str, Any] = {
        "mode": "kernel-merge",
        "repo": args.repo,
        "pr": args.pr,
        "merged": False,
        "paused": False,
    }
    notes: list[str] = []
    try:
        result = merge_kernel_pr(
            gh,
            args.repo,
            args.pr,
            head_sha_hint=args.head_sha.strip(),
            review_app_id=review_app_id,
            method=args.merge_method,
            title=args.title,
            message=args.message,
            pause_value=args.pause_value,
            paused_value=args.paused_value,
            native_check=args.native_check,
            native_app_id=native_app_id,
            status_creator_allowlist=status_creator_allowlist,
            wait_seconds=args.wait_seconds,
            poll_interval=args.poll_interval,
            issue_number=args.issue,
            notes=notes,
            verify_repo=args.verify_repo,
            review_wait_seconds=args.review_wait_seconds,
            review_poll_seconds=args.review_poll_interval,
        )
    except KernelMergeError as exc:
        result["reason"] = str(exc)
        print(f"kernel_merge: {exc}", file=sys.stderr)
        comment_on_pr(
            gh,
            args.repo,
            args.pr,
            _comment_body(str(exc), repo=args.repo, pr_number=args.pr),
        )
    except Exception as exc:  # noqa: BLE001
        result["reason"] = f"{type(exc).__name__}: {str(exc)[:400]}"
        print(f"kernel_merge: ошибка: {result['reason']}", file=sys.stderr)
    if notes:
        result["rebase_notes"] = notes

    if args.out:
        Path(args.out).write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(json.dumps(result, ensure_ascii=False))
    if result.get("merged"):
        return 0
    # kill switch — намеренная остановка, а не сбой: отдельный exit code.
    return 3 if result.get("paused") else 1


if __name__ == "__main__":
    raise SystemExit(main())
