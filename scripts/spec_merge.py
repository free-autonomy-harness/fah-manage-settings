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
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gh import GitHub  # noqa: E402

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
    data = gh.put(f"/repos/{repo}/pulls/{pr_number}/merge", payload) or {}
    if not isinstance(data, dict):
        raise SpecMergeError("неожиданный ответ GitHub на merge")
    return data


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
            data = merge_pr(
                gh,
                args.repo,
                args.pr,
                method=args.merge_method,
                title=args.title,
                message=args.message,
            )
            result["merged"] = bool(data.get("merged"))
            result["sha"] = data.get("sha")
            result["message"] = data.get("message")
            if not result["merged"]:
                result["reason"] = str(data.get("message") or "GitHub не слил PR")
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
