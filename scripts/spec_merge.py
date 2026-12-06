#!/usr/bin/env python3
"""Доверенный merge SPEC PR (admin-путь).

Зачем: `SPEC.md` — data-файл (снимок требований проекта), а не код. Его
merge не должен ждать человека: иначе жизненный цикл «verdict done ->
требования в SPEC.md -> надзор от спецификации» останавливается на ручном
шаге, а харнес должен работать 24/7 без владельца.

Жёсткий guard: merge разрешён **только** если PR меняет ровно один файл из
списка `allowed_files` (по умолчанию `SPEC.md`). Ветка в `main` закрыта
branch protection (обязательные `harness/verify` и `external/verify`), поэтому
здесь нужен admin-токен (у Admin App есть `Administration: write`), а
`enforce_admins=false` позволяет обойти её. Обход защиты допустим только
для data-файла: код в такой PR не попадёт — guard это проверяет.

Скрипт fail-soft по отношению к вызывающему: при отказе (403/405/не тот
файл) он возвращает ненулевой код и понятную причину, а PR остаётся открытым
— merge всё равно может сделать человек.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gh import GitHub, GitHubError  # noqa: E402

DEFAULT_ALLOWED_FILES = ("SPEC.md",)


class SpecMergeError(RuntimeError):
    """Ошибка доверенного merge SPEC PR."""


def changed_files(gh: Any, repo: str, pr_number: int) -> list[str]:
    """Список файлов, изменённых в PR."""
    data = gh.get(f"/repos/{repo}/pulls/{pr_number}/files?per_page=100") or []
    if not isinstance(data, list):
        raise SpecMergeError("GitHub вернул не список файлов PR")
    return [str(item.get("filename") or "") for item in data if isinstance(item, dict)]


def check_files(files: list[str], allowed: tuple[str, ...]) -> None:
    """Guard: в PR только разрешённые data-файлы.

    Ничего лишнего (код, workflow, конфиг) в такой PR попасть не может —
    иначе обход branch protection стал бы дырой.
    """
    unexpected = [name for name in files if name not in allowed]
    if unexpected:
        raise SpecMergeError(
            "PR меняет не только data-файл(ы) "
            f"{', '.join(allowed)}: {', '.join(unexpected)} — merge запрещён"
        )
    if not files:
        raise SpecMergeError("PR пустой — нечего мержить")


def merge_pr(
    gh: Any,
    repo: str,
    pr_number: int,
    *,
    method: str = "squash",
    title: str = "",
    message: str = "",
) -> dict[str, Any]:
    """Слить PR. Возвращает ответ GitHub (merged: true/false + причина)."""
    payload: dict[str, Any] = {"merge_method": method}
    if title:
        payload["commit_title"] = title
    if message:
        payload["commit_message"] = message
    try:
        data = gh.put(f"/repos/{repo}/pulls/{pr_number}/merge", payload) or {}
    except GitHubError as exc:
        # 405 (конфликт/не тот sha) — не исключение для нас, а отказ merge.
        return {"merged": False, "message": f"GitHub API {exc.status}: {exc.body}"}
    if not isinstance(data, dict):
        raise SpecMergeError("неожиданный ответ GitHub на merge")
    return data


# Признаки конфликта ветки PR с base в ответах GitHub.
CONFLICT_MARKERS = ("merge conflict", "dirty", "out-of-date", "not mergeable")


def looks_like_conflict(reason: str) -> bool:
    text = str(reason).lower()
    return any(marker in text for marker in CONFLICT_MARKERS)


def rebase_pr(
    gh: Any,
    repo: str,
    pr_number: int,
    head_sha: str,
    *,
    poll: float = 3,
    timeout: float = 120,
    grace: float = 30,
    notes: list[str] | None = None,
) -> bool:
    """Один rebase ветки PR на актуальный base.

    True, если после rebase PR снова чистый (mergeable_state не dirty).
    Важно: сразу после update-branch state ещё dirty, пока rebase считается —
    поэтому dirty держим grace секунд, а не сдаёмся на первом опросе.
    Живой кейс: SPEC-снимок от тест-юзера конфликтует с свежим SPEC.md в
    main (PR harness-sandbox#15, run 47491097832) — rebase чинит такой PR
    без ручного вмешательства.
    """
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
            # unknown и прочее — rebase ещё считается, dirty-счётчик сбрасываем.
            dirty_since = None
        time.sleep(poll)
    return False


def comment_on_pr(gh: Any, repo: str, pr_number: int, body: str) -> None:
    """Комментарий в PR; ошибка не роняет основной поток, но видна в логе."""
    try:
        gh.post(f"/repos/{repo}/issues/{pr_number}/comments", {"body": body})
    except Exception as exc:  # noqa: BLE001
        print(f"spec_merge: cannot comment PR #{pr_number}: {exc}", file=sys.stderr)


def close_pr(gh: Any, repo: str, pr_number: int) -> bool:
    """Закрыть PR (для устаревших снимков от ботов). Ошибка = False."""
    try:
        gh.patch(f"/repos/{repo}/issues/{pr_number}", {"state": "closed"})
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"spec_merge: cannot close PR #{pr_number}: {exc}", file=sys.stderr)
        return False


def merge_spec_pr(
    gh: Any,
    repo: str,
    pr_number: int,
    *,
    head_sha: str,
    allowed: tuple[str, ...],
    method: str,
    title: str,
    message: str,
    notes: list[str] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Merge SPEC PR с одним rebase-retry при конфликте.

    После rebase guard перепроверяется (файлы PR должны остаться
    data-only). Возвращает (ответ merge, был ли rebase).
    """
    data = merge_pr(gh, repo, pr_number, method=method, title=title, message=message)
    if data.get("merged") or not looks_like_conflict(str(data.get("message") or "")):
        return data, False
    rebase_attempted = rebase_pr(gh, repo, pr_number, head_sha, notes=notes)
    if not rebase_attempted:
        return data, True
    files = changed_files(gh, repo, pr_number)
    check_files(files, allowed)
    return (
        merge_pr(gh, repo, pr_number, method=method, title=title, message=message),
        True,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="owner/name целевого репо")
    parser.add_argument("--pr", required=True, type=int, help="номер PR")
    parser.add_argument(
        "--allowed-files",
        default=",".join(DEFAULT_ALLOWED_FILES),
        help="список файлов, которые единственно можно слить (через запятую)",
    )
    parser.add_argument("--merge-method", default="squash", choices=["squash", "merge", "rebase"])
    parser.add_argument("--title", default="")
    parser.add_argument("--message", default="")
    parser.add_argument("--out", default="", help="куда писать JSON-результат")
    args = parser.parse_args(argv)

    allowed = tuple(
        item.strip() for item in args.allowed_files.split(",") if item.strip()
    ) or DEFAULT_ALLOWED_FILES
    token = os.environ.get("GH_TOKEN", "").strip()
    if not token:
        print("spec_merge: env GH_TOKEN не задан", file=sys.stderr)
        return 1
    gh = GitHub(token=token)

    result: dict[str, Any] = {
        "repo": args.repo,
        "pr": args.pr,
        "allowed_files": list(allowed),
        "merged": False,
    }
    try:
        pr = gh.get(f"/repos/{args.repo}/pulls/{args.pr}") or {}
        if pr.get("state") != "open":
            result["reason"] = f"PR уже не открыт (state={pr.get('state')})"
            result["merged"] = bool(pr.get("merged"))
            result["already_merged"] = bool(pr.get("merged"))
        elif pr.get("merged"):
            result["merged"] = True
            result["already_merged"] = True
            result["reason"] = "PR уже смержен"
        else:
            files = changed_files(gh, args.repo, args.pr)
            result["files"] = files
            check_files(files, allowed)
            head_sha = str((pr.get("head") or {}).get("sha") or "")
            notes: list[str] = []
            data, rebase_attempted = merge_spec_pr(
                gh,
                args.repo,
                args.pr,
                head_sha=head_sha,
                allowed=allowed,
                method=args.merge_method,
                title=args.title,
                message=args.message,
                notes=notes,
            )
            result["rebase_attempted"] = rebase_attempted
            if notes:
                result["rebase_notes"] = notes
            result["merged"] = bool(data.get("merged"))
            result["sha"] = data.get("sha")
            result["message"] = data.get("message")
            if not result["merged"]:
                result["reason"] = str(data.get("message") or "GitHub не слил PR")
                if rebase_attempted and looks_like_conflict(result["reason"]):
                    author = str((pr.get("user") or {}).get("login") or "")
                    body = (
                        "## spec-merge: конфликт с main\n\n"
                        "PR меняет только разрёшенный data-файл, но ветка конфликтует "
                        "с актуальным main, а rebase-retry (`update-branch`) не помог "
                        f"(ответ API: {result['reason'][:200]})."
                    )
                    if author.endswith("[bot]"):
                        body += (
                            "\n\nАвтор — бот харнеса, снимок SPEC.md будет пересоздан "
                            "следующим вердиктом тест-юзера: закрываю как устаревший."
                        )
                        result["closed"] = close_pr(gh, args.repo, args.pr)
                    comment_on_pr(gh, args.repo, args.pr, body)
    except SpecMergeError as exc:
        result["reason"] = str(exc)
        print(f"spec_merge: {exc}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001
        result["reason"] = f"{type(exc).__name__}: {str(exc)[:400]}"
        print(f"spec_merge: ошибка: {result['reason']}", file=sys.stderr)

    if args.out:
        Path(args.out).write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("merged") else 1


if __name__ == "__main__":
    raise SystemExit(main())
