#!/usr/bin/env python3
"""P-H2.7c: доверенный merger meta-edit PR (admin-путь).

Зачем: мета-редактор (`core / harness-edit`) только создаёт PR в
work-репозитории и **не** merge'ит его. Merge выполняет этот процесс — он
живёт в репозитории доверенных настроек, куда у ворка агента нет пути.

Двойной гейт (обе части обязательны):

1. независимый LLM-ревьюер в `harness-verify` поставил check run
   `meta-review` на **head SHA** этого PR с conclusion `success`;
2. этот merger: PR несёт label `harness:meta-edit`, меняет ровно один файл
   из allow-list мета-редактора, kill switch `HARNESS_META_EDIT_PAUSE` не
   выключен.

Ветка в `main` закрыта branch protection, поэтому merge идёт admin-токеном
(у Admin App есть `Administration: write`, а в целевых репо
`enforce_admins=false`). Обход защиты допустим только для allow-list
компонента базового харнеса — guard это проверяет.

Fail-closed: любой сбой (нет label, не тот файл, нет/неуспешный review,
неизвестное состояние kill switch, конфликт без успешного rebase) — merge не
выполняется, причина уходит в stderr и в JSON-лог (step summary).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gh import GitHub, GitHubError  # noqa: E402

# Allow-list P-H2.5 (те же компоненты, что и у мета-редактора в core).
# Пути записаны в каноне checkout'а work-репозитория; пути с префиксом
# `work/` (workspace-канон core) тоже принимаются — нормализация снимает его.
ALLOWED_FILES = ("scripts/prompt.md", "memory/playbook.md")
WORK_PREFIX = "work/"
PR_LABEL = "harness:meta-edit"
CHECK_NAME = "meta-review"
PAUSE_VARIABLE = "HARNESS_META_EDIT_PAUSE"
DEFAULT_REPO = "free-autonomy-harness/harness-work"


class HarnessEditMergeError(RuntimeError):
    """Guard-отказ: merge запрещён."""


# --------------------------------------------------------------------- guards
def normalize_path(raw: str) -> str:
    """Привести путь файла к канону work-репозитория."""
    path = str(raw or "").strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    if path.startswith("/"):
        raise HarnessEditMergeError(f"unsafe file path {raw!r}")
    parts = [part for part in path.split("/") if part]
    if not parts or any(part in (".", "..") for part in parts):
        raise HarnessEditMergeError(f"unsafe file path {raw!r}")
    canonical = "/".join(parts)
    if canonical.startswith(WORK_PREFIX):
        canonical = canonical[len(WORK_PREFIX) :]
    return canonical


def check_files(files: list[str]) -> str:
    """Guard: ровно один файл из allow-list мета-редактора.

    Ничего лишнего (код, workflow, конфиг, snapshot памяти) в такой PR
    попасть не может — иначе обход branch protection стал бы дырой.
    """
    if not files:
        raise HarnessEditMergeError("PR пустой — нечего мержить")
    normalized = [normalize_path(name) for name in files]
    unique = list(dict.fromkeys(normalized))
    if len(unique) != 1:
        raise HarnessEditMergeError(
            "meta-edit должен менять ровно один файл из allow-list "
            f"({', '.join(ALLOWED_FILES)}), а меняет: {', '.join(unique)}"
        )
    target = unique[0]
    if target not in ALLOWED_FILES:
        raise HarnessEditMergeError(
            f"файл {target!r} вне allow-list мета-редактора "
            f"({', '.join(ALLOWED_FILES)}) — merge запрещён"
        )
    return target


def pr_labels(pr: dict[str, Any]) -> set[str]:
    """Множество label'ов PR."""
    return {
        str(item.get("name") or "")
        for item in (pr.get("labels") or [])
        if isinstance(item, dict)
    }


def check_label(pr: dict[str, Any], label: str = PR_LABEL) -> None:
    """Guard: PR помечен `harness:meta-edit` (иначе это не meta-edit)."""
    labels = pr_labels(pr)
    if label not in labels:
        raise HarnessEditMergeError(
            f"у PR нет label {label!r} (есть: {', '.join(sorted(labels)) or 'нет'}) — "
            "merge запрещён"
        )


# ------------------------------------------------------------------ API-пробы
def changed_files(gh: Any, repo: str, pr_number: int) -> list[dict[str, Any]]:
    """Файлы PR (с patch, если GitHub его отдаёт)."""
    data = gh.get(f"/repos/{repo}/pulls/{pr_number}/files?per_page=100") or []
    if not isinstance(data, list):
        raise HarnessEditMergeError("GitHub вернул не список файлов PR")
    return [item for item in data if isinstance(item, dict)]


def diff_fingerprint(files: list[dict[str, Any]]) -> str:
    """Отпечаток именно изменения (added/removed строки), без контекста.

    Используется после rebase: если содержимое правки не изменилось, вердикт
    ревьюера остаётся применимым к новому head SHA. Изменился контекст
    (база тронула соседние строки) — отпечаток тот же; изменилась сама
    правка — отпечаток другой, merge блокируется.
    """
    chunks: list[str] = []
    for item in sorted(files, key=lambda f: str(f.get("filename") or "")):
        name = normalize_path(str(item.get("filename") or ""))
        patch = str(item.get("patch") or "")
        added = [
            line
            for line in patch.splitlines()
            if line.startswith("+") and not line.startswith("+++")
        ]
        removed = [
            line
            for line in patch.splitlines()
            if line.startswith("-") and not line.startswith("---")
        ]
        chunks.append(f"{name}\n+{'|'.join(added)}\n-{'|'.join(removed)}")
    digest = hashlib.sha256("\n".join(chunks).encode("utf-8")).hexdigest()
    return digest


def review_verdict(
    gh: Any,
    repo: str,
    head_sha: str,
    check_name: str = CHECK_NAME,
) -> tuple[bool, str, dict[str, Any]]:
    """Проверить check run ревьюера на head SHA.

    Возвращает (ok, причина, check_run). Fail-closed: отсутствие check run'а,
    незавершённый статус или conclusion != success — merge запрещён.
    """
    try:
        data = gh.get(f"/repos/{repo}/commits/{head_sha}/check-runs?per_page=100") or {}
    except GitHubError as exc:
        return (
            False,
            f"не удалось прочитать check runs ({exc.status}): Admin App нужен "
            "Checks: read на целевом репо",
            {},
        )
    if not isinstance(data, dict):
        return False, "GitHub вернул неожиданный payload check runs", {}
    runs = [
        run
        for run in (data.get("check_runs") or [])
        if isinstance(run, dict) and str(run.get("name") or "") == check_name
    ]
    if not runs:
        return (
            False,
            f"check run {check_name!r} на head {head_sha[:12]} не найден — "
            "ревью не проходило",
            {},
        )
    latest = max(runs, key=lambda run: int(run.get("id") or 0))
    run_sha = str(latest.get("head_sha") or "")
    if run_sha and run_sha != head_sha:
        return (
            False,
            f"последний check run {check_name!r} относится к другому SHA "
            f"({run_sha[:12]} != {head_sha[:12]})",
            latest,
        )
    status = str(latest.get("status") or "")
    conclusion = str(latest.get("conclusion") or "")
    if status != "completed":
        return False, f"check run {check_name!r} ещё не завершён (status={status})", latest
    if conclusion != "success":
        return (
            False,
            f"check run {check_name!r} неуспешен (conclusion={conclusion or 'none'})",
            latest,
        )
    return True, f"check run {check_name!r} = success", latest


def repo_variable(gh: Any, repo: str, name: str) -> str | None:
    """Прочитать repo variable (None, если её нет)."""
    try:
        data = gh.get(f"/repos/{repo}/actions/variables/{name}")
    except GitHubError as exc:
        if exc.status == 404:
            return None
        raise HarnessEditMergeError(
            f"не удалось прочитать repo variable {name!r} ({exc.status})"
        ) from exc
    if not isinstance(data, dict):
        raise HarnessEditMergeError(f"repo variable {name!r}: неожиданный payload")
    value = data.get("value")
    return None if value is None else str(value)


def pause_state(
    gh: Any,
    repo: str,
    *,
    variable: str = PAUSE_VARIABLE,
    explicit_value: str | None = None,
) -> tuple[bool, str]:
    """Kill switch: (paused, описание источников).

    Источники (любой из них = "true" → пауза):

    - явное значение ``--pause-value`` (repo variable репозитория настроек,
      передаётся workflow как ``vars.HARNESS_META_EDIT_PAUSE``);
    - repo variable целевого репозитория (``/repos/{repo}/actions/variables``).

    Отсутствие переменной = «не на паузе». Ошибка чтения (403 и прочее) —
    fail-closed: merge запрещён, потому что состояние kill switch неизвестно.
    """
    sources: list[str] = []
    paused = False
    explicit_given = explicit_value is not None and str(explicit_value).strip()
    if explicit_given:
        value = str(explicit_value).strip()
        sources.append(f"workflow variable={value!r}")
        paused = paused or value.lower() == "true"
    try:
        repo_value = repo_variable(gh, repo, variable)
    except HarnessEditMergeError as exc:
        if explicit_given:
            # Явный kill switch из репозитория настроек задан — он
            # авторитетен, и нечитаемая переменная целевого репо его не
            # отменяет (но остаётся видна в логе).
            sources.append(f"repo variable {repo}/{variable}: не прочитана ({exc})")
            return paused, "; ".join(sources)
        raise HarnessEditMergeError(
            f"состояние kill switch {variable!r} неизвестно ({exc}) — merge запрещён; "
            "выдайте Admin App право Variables или задайте переменную в репозитории настроек"
        ) from exc
    if repo_value is None:
        sources.append(f"repo variable {repo}/{variable}: не задана")
    else:
        value = repo_value.strip()
        sources.append(f"repo variable {repo}/{variable}={value!r}")
        paused = paused or value.lower() == "true"
    description = "; ".join(sources)
    return paused, description


# --------------------------------------------------------------------- merge
# Признаки конфликта ветки PR с base в ответах GitHub.
CONFLICT_MARKERS = ("merge conflict", "dirty", "out-of-date", "not mergeable")

# Тайминги rebase-retry (update-branch). Значения — модульные, чтобы тесты
# могли подменить их без сетевых задержек.
REBASE_POLL = 3.0
REBASE_TIMEOUT = 120.0
REBASE_GRACE = 30.0


def looks_like_conflict(reason: str) -> bool:
    text = str(reason).lower()
    return any(marker in text for marker in CONFLICT_MARKERS)


def merge_pr(
    gh: Any,
    repo: str,
    pr_number: int,
    *,
    head_sha: str,
    method: str = "squash",
    title: str = "",
    message: str = "",
) -> dict[str, Any]:
    """Слить PR (с проверкой head SHA, чтобы не слить другой коммит)."""
    payload: dict[str, Any] = {"merge_method": method}
    if head_sha:
        payload["sha"] = head_sha
    if title:
        payload["commit_title"] = title
    if message:
        payload["commit_message"] = message
    try:
        data = gh.put(f"/repos/{repo}/pulls/{pr_number}/merge", payload) or {}
    except GitHubError as exc:
        # 405 (конфликт/не тот sha) — не исключение, а отказ merge.
        return {"merged": False, "message": f"GitHub API {exc.status}: {exc.body}"}
    if not isinstance(data, dict):
        raise HarnessEditMergeError("неожиданный ответ GitHub на merge")
    return data


def rebase_pr(
    gh: Any,
    repo: str,
    pr_number: int,
    head_sha: str,
    *,
    poll: float | None = None,
    timeout: float | None = None,
    grace: float | None = None,
    notes: list[str] | None = None,
) -> bool:
    """Один rebase ветки PR на актуальный base (update-branch).

    True, если после rebase PR снова чистый (mergeable_state не dirty).
    """
    poll = REBASE_POLL if poll is None else poll
    timeout = REBASE_TIMEOUT if timeout is None else timeout
    grace = REBASE_GRACE if grace is None else grace
    if not head_sha:
        return False
    try:
        resp = gh.put(
            f"/repos/{repo}/pulls/{pr_number}/update-branch",
            {"expected_head_sha": head_sha},
        )
        if notes is not None:
            notes.append(f"update-branch: {str(resp)[:200]}")
    except Exception as exc:  # noqa: BLE001 — rebase best-effort, дальше merge решит
        if notes is not None:
            notes.append(f"update-branch failed: {type(exc).__name__}: {str(exc)[:200]}")
        return False
    deadline = time.monotonic() + timeout
    dirty_since: float | None = None
    while time.monotonic() < deadline:
        pr = gh.get(f"/repos/{repo}/pulls/{pr_number}") or {}
        if not isinstance(pr, dict):
            return False
        state = str(pr.get("mergeable_state") or "")
        if state in ("clean", "unstable", "has_hooks"):
            return True
        if state == "dirty":
            if dirty_since is None:
                dirty_since = time.monotonic()
            elif time.monotonic() - dirty_since > grace:
                return False
        else:
            dirty_since = None
        time.sleep(poll)
    return False


def comment_on_pr(gh: Any, repo: str, pr_number: int, body: str) -> bool:
    """Комментарий в PR; ошибка не роняет поток, но видна в логе."""
    try:
        gh.post(f"/repos/{repo}/issues/{pr_number}/comments", {"body": body})
        return True
    except Exception as exc:  # noqa: BLE001
        print(
            f"harness_edit_merge: cannot comment PR #{pr_number}: {exc}", file=sys.stderr
        )
        return False


def _comment_body(reason: str, *, repo: str, pr_number: int) -> str:
    return "\n".join(
        [
            "## manage / harness-edit-merge: merge не выполнен",
            "",
            f"- PR: `{repo}#{pr_number}`",
            f"- Причина: {reason}",
            "",
            "Merge meta-edit PR выполняет доверенный merger после успешного",
            "независимого ревью (check run `meta-review`) и всех guard'ов.",
            "",
        ]
    )


# ----------------------------------------------------------------------- main
def merge_meta_edit_pr(
    gh: Any,
    repo: str,
    pr_number: int,
    *,
    method: str = "squash",
    title: str = "",
    message: str = "",
    pause_variable: str = PAUSE_VARIABLE,
    pause_value: str | None = None,
    check_name: str = CHECK_NAME,
    notes: list[str] | None = None,
) -> dict[str, Any]:
    """Проверить все гейты и (если всё зелёное) слить meta-edit PR."""
    result: dict[str, Any] = {
        "mode": "harness-edit-merge",
        "repo": repo,
        "pr": pr_number,
        "merged": False,
        "paused": False,
        "rebase_attempted": False,
    }
    pr = gh.get(f"/repos/{repo}/pulls/{pr_number}") or {}
    if not isinstance(pr, dict):
        raise HarnessEditMergeError(f"GitHub вернул неожиданный payload PR #{pr_number}")

    state = str(pr.get("state") or "")
    if pr.get("merged") or state == "closed" and pr.get("merged_at"):
        result["merged"] = True
        result["already_merged"] = True
        result["reason"] = "PR уже смержен"
        return result
    if state != "open":
        raise HarnessEditMergeError(f"PR не открыт (state={state}) — merge запрещён")

    head = pr.get("head") or {}
    head_sha = str(head.get("sha") or "")
    result["head_sha"] = head_sha
    if not head_sha:
        raise HarnessEditMergeError("у PR нет head SHA")

    # Гейт 0: kill switch. Проверяется первым — он должен останавливать
    # merge, даже если остальные гейты зелёные.
    paused, pause_source = pause_state(
        gh, repo, variable=pause_variable, explicit_value=pause_value
    )
    result["pause_source"] = pause_source
    result["paused"] = paused
    if paused:
        result["reason"] = f"kill switch {pause_variable}: {pause_source}"
        comment_on_pr(
            gh,
            repo,
            pr_number,
            _comment_body(result["reason"], repo=repo, pr_number=pr_number),
        )
        return result

    # Гейт 1: label.
    check_label(pr)

    # Гейт 2: ровно один файл из allow-list.
    files = changed_files(gh, repo, pr_number)
    file_names = [str(item.get("filename") or "") for item in files]
    result["files"] = file_names
    result["file"] = check_files(file_names)
    fingerprint = diff_fingerprint(files)

    # Гейт 3: независимый review на head SHA.
    ok, reason, _run = review_verdict(gh, repo, head_sha, check_name=check_name)
    result["review"] = reason
    if not ok:
        raise HarnessEditMergeError(reason)

    data = merge_pr(
        gh,
        repo,
        pr_number,
        head_sha=head_sha,
        method=method,
        title=title,
        message=message,
    )
    if not data.get("merged") and looks_like_conflict(str(data.get("message") or "")):
        # Конфликт с main: один rebase-retry, как в spec-merge.
        result["rebase_attempted"] = True
        rebased = rebase_pr(gh, repo, pr_number, head_sha, notes=notes)
        if not rebased:
            result["reason"] = "конфликт с main, rebase (update-branch) не помог"
            result["merge_message"] = str(data.get("message") or "")
            comment_on_pr(
                gh,
                repo,
                pr_number,
                _comment_body(result["reason"], repo=repo, pr_number=pr_number),
            )
            return result
        pr_after = gh.get(f"/repos/{repo}/pulls/{pr_number}") or {}
        head_after = str((pr_after.get("head") or {}).get("sha") or "")
        files_after = changed_files(gh, repo, pr_number)
        names_after = [str(item.get("filename") or "") for item in files_after]
        result["files"] = names_after
        result["file"] = check_files(names_after)
        if diff_fingerprint(files_after) != fingerprint:
            # Правка изменилась после rebase — вердикт ревьюера больше не
            # применим, merge запрещён (нужен новый review).
            result["reason"] = (
                "после rebase изменилось содержимое правки — нужно новое ревью"
            )
            comment_on_pr(
                gh,
                repo,
                pr_number,
                _comment_body(result["reason"], repo=repo, pr_number=pr_number),
            )
            return result
        if not head_after:
            result["reason"] = "после rebase у PR нет head SHA"
            return result
        result["head_sha"] = head_after
        data = merge_pr(
            gh,
            repo,
            pr_number,
            head_sha=head_after,
            method=method,
            title=title,
            message=message,
        )

    result["merged"] = bool(data.get("merged"))
    result["sha"] = data.get("sha")
    result["message"] = data.get("message")
    if not result["merged"]:
        result["reason"] = str(data.get("message") or "GitHub не слил PR")
        comment_on_pr(
            gh,
            repo,
            pr_number,
            _comment_body(result["reason"], repo=repo, pr_number=pr_number),
        )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=DEFAULT_REPO, help="owner/<work-repo>")
    parser.add_argument("--pr", required=True, type=int, help="номер PR")
    parser.add_argument("--merge-method", default="squash", choices=["squash", "merge", "rebase"])
    parser.add_argument("--title", default="")
    parser.add_argument("--message", default="")
    parser.add_argument(
        "--pause-variable",
        default=PAUSE_VARIABLE,
        help="имя repo variable — kill switch мета-редактора",
    )
    parser.add_argument(
        "--pause-value",
        default=None,
        help="явное значение kill switch (из vars.* репозитория настроек)",
    )
    parser.add_argument("--out", default="", help="куда писать JSON-результат")
    args = parser.parse_args(argv)

    token = os.environ.get("GH_TOKEN", "").strip()
    if not token:
        print("harness_edit_merge: env GH_TOKEN не задан", file=sys.stderr)
        return 1
    gh = GitHub(token=token)

    result: dict[str, Any] = {
        "mode": "harness-edit-merge",
        "repo": args.repo,
        "pr": args.pr,
        "merged": False,
        "paused": False,
    }
    notes: list[str] = []
    try:
        result = merge_meta_edit_pr(
            gh,
            args.repo,
            args.pr,
            method=args.merge_method,
            title=args.title,
            message=args.message,
            pause_variable=args.pause_variable,
            pause_value=args.pause_value,
            notes=notes,
        )
    except HarnessEditMergeError as exc:
        result["reason"] = str(exc)
        print(f"harness_edit_merge: {exc}", file=sys.stderr)
        comment_on_pr(
            gh,
            args.repo,
            args.pr,
            _comment_body(str(exc), repo=args.repo, pr_number=args.pr),
        )
    except Exception as exc:  # noqa: BLE001
        result["reason"] = f"{type(exc).__name__}: {str(exc)[:400]}"
        print(f"harness_edit_merge: ошибка: {result['reason']}", file=sys.stderr)
    if notes:
        result["rebase_notes"] = notes

    if args.out:
        Path(args.out).write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(json.dumps(result, ensure_ascii=False))
    if result.get("merged"):
        return 0
    # Kill switch — намеренная остановка, а не сбой.
    return 0 if result.get("paused") else 1


if __name__ == "__main__":
    raise SystemExit(main())
