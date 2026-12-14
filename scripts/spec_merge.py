#!/usr/bin/env python3
"""Доверенный merge SPEC PR (admin-путь).

Зачем: `SPEC.md` в корне проекта — data-файл (снимок требований), а не код.
Его merge не должен ждать человека: иначе жизненный цикл «verdict done ->
требования в SPEC.md -> надзор от спецификации» останавливается на ручном
шаге, а харнес должен работать 24/7 без владельца.

Инварианты (все обязательны, fail-closed):

- PR меняет РОВНО ОДИН файл и это ровно `SPEC.md` в корне репозитория:
  allow-list зашит в код (``ALLOWED_DATA_FILES``), workflow не может его
  расширить; пути под `.github/`, `scripts/`, `publish/` отклоняются явно;
- target-репозиторий входит в ``ALLOWED_REPOS`` (deny by default);
- PR открыт, base = ``main``, base repo = target, head repo = base repo
  (форк/чужой PR запрещён);
- автор PR — участник org (OWNER/MEMBER/COLLABORATOR) или доверенный бот
  харнеса;
- head SHA передаётся в merge payload (``sha``): если ветка обновится между
  guard и merge, GitHub отклонит merge, а не сольёт другой коммит. После
  rebase PR перечитывается, и merge идёт только на head, который наблюдали
  после rebase; если head успел измениться ещё раз — отказ.

Ветка в `main` закрыта branch protection (обязательные `harness/verify` и
`external/verify`), поэтому здесь нужен admin-токен (у Admin App есть
`Administration: write`), а `enforce_admins=false` позволяет обойти её.
Обход защиты допустим только для data-файла: код в такой PR не попадёт.

Скрипт fail-soft по отношению к вызывающему: при отказе (403/405/не тот
файл) он возвращает ненулевой код и понятную причину, а PR остаётся открытым
— merge всё равно может сделать человек.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gh import GitHub, GitHubError  # noqa: E402

# Единственный merge-able data-файл: SPEC.md в корне проекта. Список зашит в
# код и не приходит из workflow input: иначе admin-обход branch protection
# можно было бы направить на произвольный файл.
ALLOWED_DATA_FILES = ("SPEC.md",)
# Defense in depth: даже если allow-list когда-нибудь расширят, эти префиксы
# (код, workflow, публикации) не могут быть data-файлами.
FORBIDDEN_PREFIXES = (".github/", "scripts/", "publish/")

# SPEC PR мержится только в main проекта.
BASE_REF = "main"

# Deny by default: admin-merge SPEC PR разрешён только в известные проекты
# харнеса. Новый проект добавляется сюда policy-PR'ом; инфраструктурные репо
# (fah-manage-settings, fah-verify, fah-core, fah-work) не входят никогда.
ALLOWED_REPOS = frozenset(
    {
        "free-autonomy-harness/fain",
        "free-autonomy-harness/harness-console",
        "free-autonomy-harness/influencer",
        "free-autonomy-harness/integrations",
    }
)
_ALLOWED_REPOS_FOLDED = frozenset(repo.casefold() for repo in ALLOWED_REPOS)

# Автор PR: участник org/владелец или доверенный бот харнеса (SPEC PR
# создаёт test-user своим App-токеном, его author_association=NONE).
ALLOWED_AUTHOR_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
TRUSTED_BOT_AUTHORS = frozenset(
    {
        "free-autonomy-harness-bot[bot]",
        "free-autonomy-harness-settings[bot]",
    }
)

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")

# Пагинация files API: guard не имеет права полагаться на «первой страницы
# хватит», но и бесконечный цикл на некорректном payload недопустим.
MAX_FILES_PAGES = 40  # GitHub отдаёт максимум 3000 файлов на PR


class SpecMergeError(RuntimeError):
    """Ошибка доверенного merge SPEC PR."""


# ------------------------------------------------------------------- guards
def check_repo(repo: str) -> str:
    """Target repo только из allow-list (deny by default)."""
    value = str(repo or "")
    if not REPO_RE.fullmatch(value):
        raise SpecMergeError(f"некорректный repo {repo!r}: нужно owner/name")
    if value.casefold() not in _ALLOWED_REPOS_FOLDED:
        raise SpecMergeError(
            f"repo {value!r} не входит в allow-list SPEC merge "
            f"({', '.join(sorted(ALLOWED_REPOS))}) — merge запрещён"
        )
    return value


def _side_repo_full_name(side: Any) -> str:
    """full_name репозитория из base/head PR payload ('' если не отдан)."""
    if not isinstance(side, dict):
        return ""
    repo = side.get("repo")
    if not isinstance(repo, dict):
        return ""
    return str(repo.get("full_name") or "")


def author_allowed(association: str, login: str) -> bool:
    """Автор PR доверенный: участник org или известный бот харнеса."""
    if str(association or "").upper() in ALLOWED_AUTHOR_ASSOCIATIONS:
        return True
    return str(login or "").strip().casefold() in TRUSTED_BOT_AUTHORS


def check_pr_scope(
    pr: dict[str, Any], repo: str, *, base_ref: str = BASE_REF
) -> None:
    """Guard: PR принадлежит target repo, base — ожидаемая ветка, не форк.

    Повторяется и после rebase: PR мог быть подменён/переоткрыт из форка,
    пока шёл merge.
    """
    if not isinstance(pr, dict):
        raise SpecMergeError("GitHub вернул неожиданный payload PR")
    base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
    head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
    base_repo = _side_repo_full_name(base)
    head_repo = _side_repo_full_name(head)
    if base_repo.casefold() != str(repo).casefold():
        raise SpecMergeError(
            f"base repo PR ({base_repo or 'неизвестно'}) не совпадает с "
            f"target {repo!r} — merge запрещён"
        )
    if head_repo.casefold() != base_repo.casefold():
        raise SpecMergeError(
            f"head PR из другого репозитория ({head_repo or 'неизвестно'}) — "
            "форк/чужой PR, merge запрещён"
        )
    if str(base.get("ref") or "") != base_ref:
        raise SpecMergeError(
            f"SPEC merge разрешён только в base {base_ref!r}, "
            f"а не в {base.get('ref')!r}"
        )
    user = pr.get("user") if isinstance(pr.get("user"), dict) else {}
    login = str(user.get("login") or "")
    association = str(pr.get("author_association") or "")
    if not author_allowed(association, login):
        raise SpecMergeError(
            f"автор PR {login or 'неизвестно'} (author_association="
            f"{association or 'missing'}) не участник org и не доверенный бот "
            "харнеса — merge запрещён"
        )


def head_sha_of(pr: dict[str, Any]) -> str:
    """Exact head SHA PR; empty/не-hex отклоняется (merge без sha запрещён)."""
    if not isinstance(pr, dict):
        raise SpecMergeError("GitHub вернул неожиданный payload PR")
    head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
    sha = str(head.get("sha") or "")
    if not SHA_RE.fullmatch(sha):
        raise SpecMergeError(
            f"у PR нет exact 40-символьного head SHA ({sha or 'missing'!r}) — "
            "merge без sha запрещён"
        )
    return sha


def _validate_literal_path(raw: str) -> str:
    """Literal path без нормализации: alias/whitespace/.. не проходят."""
    path = str(raw or "")
    if path != path.strip() or not path:
        raise SpecMergeError(f"небезопасный путь {raw!r} — merge запрещён")
    if "\\" in path or path.startswith("/") or path.startswith("./"):
        raise SpecMergeError(f"небезопасный путь {raw!r} — merge запрещён")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise SpecMergeError(f"небезопасный путь {raw!r} — merge запрещён")
    return path


def check_files(files: list[str]) -> str:
    """Guard: PR меняет ровно один разрешённый data-файл.

    Ровно один файл и только literal `SPEC.md` из allow-list: код, workflow,
    конфиг или публикации в такой PR попасть не могут — иначе обход branch
    protection стал бы дырой. Allow-list не параметризован: расширить его
    из workflow/CLI нельзя.
    """
    if not files:
        raise SpecMergeError("PR пустой — нечего мержить")
    if len(files) != 1:
        raise SpecMergeError(
            "SPEC merge разрешён только для ровно одного data-файла "
            f"({', '.join(ALLOWED_DATA_FILES)}), а PR меняет {len(files)}: "
            f"{', '.join(files)}"
        )
    name = _validate_literal_path(str(files[0] or ""))
    lowered = name.casefold()
    for prefix in FORBIDDEN_PREFIXES:
        if lowered.startswith(prefix):
            raise SpecMergeError(
                f"файл {name!r} лежит под {prefix!r} — это код/workflow/"
                "публикации, а не data-файл; merge запрещён"
            )
    if name not in ALLOWED_DATA_FILES:
        raise SpecMergeError(
            f"файл {name!r} вне allow-list data-файлов "
            f"({', '.join(ALLOWED_DATA_FILES)}) — merge запрещён"
        )
    return name


# -------------------------------------------------------------------- files
def pr_changed_files_count(pr: dict[str, Any]) -> int:
    """Заявленное PR число изменённых файлов (без него полноту не проверить)."""
    if not isinstance(pr, dict):
        raise SpecMergeError("GitHub вернул неожиданный payload PR")
    value = pr.get("changed_files")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise SpecMergeError(
            f"PR payload без корректного changed_files ({value!r}) — "
            "полноту списка файлов не проверить, merge запрещён"
        )
    return value


def changed_files(
    gh: Any, repo: str, pr_number: int, *, expected_count: int
) -> list[dict[str, Any]]:
    """Файлы PR, ВСЕ страницы files API, со сверкой с PR changed_files.

    GitHub пагинирует endpoint (100 на страницу, до 3000 файлов на PR).
    Расхождение с `changed_files` из PR payload означает неполный список
    (или подмену) → fail-closed.
    """
    out: list[dict[str, Any]] = []
    page = 1
    while True:
        data = gh.get(
            f"/repos/{repo}/pulls/{pr_number}/files?per_page=100&page={page}"
        ) or []
        if not isinstance(data, list):
            raise SpecMergeError("GitHub вернул не список файлов PR")
        out.extend(item for item in data if isinstance(item, dict))
        if len(data) < 100:
            break
        page += 1
        if page > MAX_FILES_PAGES:
            raise SpecMergeError(
                "список файлов PR не уместился в лимит страниц — merge запрещён"
            )
    if int(expected_count) != len(out):
        raise SpecMergeError(
            f"неполный список файлов PR: API={len(out)}, "
            f"PR={int(expected_count)} — merge запрещён"
        )
    return out


def file_names(entries: list[dict[str, Any]]) -> list[str]:
    """Имена файлов из entries files API."""
    return [str(item.get("filename") or "") for item in entries]


# -------------------------------------------------------------------- merge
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
    """Слить PR ровно на проверенном head SHA.

    `sha` в payload — это TOCTOU-защита: GitHub откажет, если head успел
    измениться после guard'ов, вместо merge другого коммита.
    """
    if not SHA_RE.fullmatch(str(head_sha or "")):
        raise SpecMergeError(
            f"merge без exact head SHA ({head_sha or 'missing'!r}) запрещён"
        )
    payload: dict[str, Any] = {"merge_method": method, "sha": head_sha}
    if title:
        payload["commit_title"] = title
    if message:
        payload["commit_message"] = message
    try:
        data = gh.put(f"/repos/{repo}/pulls/{pr_number}/merge", payload) or {}
    except GitHubError as exc:
        # 405/409 (конфликт/не тот sha) — не исключение для нас, а отказ merge.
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
) -> tuple[bool, str]:
    """Один rebase ветки PR на актуальный base.

    Возвращает ``(успех, head SHA, который наблюдали последним)``. True, если
    после rebase PR снова чистый (mergeable_state не dirty). Важно: сразу
    после update-branch state ещё dirty, пока rebase считается — поэтому
    dirty держим grace секунд, а не сдаёмся на первом опросе. Живой кейс:
    SPEC-снимок от тест-юзера конфликтует с свежим SPEC.md в main
    (PR harness-sandbox#15, run 47491097832) — rebase чинит такой PR
    без ручного вмешательства.
    """
    if not head_sha:
        return False, ""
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
        return False, ""
    deadline = time.monotonic() + timeout
    dirty_since: float | None = None
    observed_head = ""
    while time.monotonic() < deadline:
        pr = gh.get(f"/repos/{repo}/pulls/{pr_number}") or {}
        if not isinstance(pr, dict):
            return False, observed_head
        observed_head = str((pr.get("head") or {}).get("sha") or "") or observed_head
        state = str(pr.get("mergeable_state") or "")
        if state in ("clean", "unstable", "has_hooks"):
            return True, observed_head
        if state == "dirty":
            if dirty_since is None:
                dirty_since = time.monotonic()
            elif time.monotonic() - dirty_since > grace:
                return False, observed_head
        else:
            # unknown и прочее — rebase ещё считается, dirty-счётчик сбрасываем.
            dirty_since = None
        time.sleep(poll)
    return False, observed_head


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


def get_pr(gh: Any, repo: str, pr_number: int) -> dict[str, Any]:
    """Свежий PR payload (dict) или fail-closed."""
    pr = gh.get(f"/repos/{repo}/pulls/{pr_number}") or {}
    if not isinstance(pr, dict):
        raise SpecMergeError(f"GitHub вернул неожиданный payload PR #{pr_number}")
    return pr


def merge_spec_pr(
    gh: Any,
    repo: str,
    pr_number: int,
    *,
    head_sha: str,
    method: str,
    title: str,
    message: str,
    notes: list[str] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Merge SPEC PR с одним rebase-retry при конфликте.

    До merge: ``sha`` в payload фиксирует проверенный head. После rebase:
    PR перечитывается, scope/автор/файлы перепроверяются на новом head, и
    merge идёт только если head не изменился ещё раз с момента, когда
    rebase наблюдал его чистым. Возвращает (ответ merge, был ли rebase).
    """
    data = merge_pr(
        gh,
        repo,
        pr_number,
        head_sha=head_sha,
        method=method,
        title=title,
        message=message,
    )
    if data.get("merged") or not looks_like_conflict(str(data.get("message") or "")):
        return data, False
    rebased, observed_head = rebase_pr(gh, repo, pr_number, head_sha, notes=notes)
    if not rebased:
        return data, True
    pr_after = get_pr(gh, repo, pr_number)
    if str(pr_after.get("state") or "") != "open" or pr_after.get("merged"):
        raise SpecMergeError(
            "PR перестал быть открытым во время rebase — merge запрещён"
        )
    check_pr_scope(pr_after, repo)
    head_after = head_sha_of(pr_after)
    if not observed_head:
        raise SpecMergeError(
            "после rebase не удалось зафиксировать head SHA — merge запрещён"
        )
    if head_after != observed_head:
        raise SpecMergeError(
            "head SHA изменился после rebase "
            f"(наблюдали {observed_head[:12]}, сейчас {head_after[:12]}) — "
            "merge запрещён"
        )
    files = file_names(
        changed_files(
            gh,
            repo,
            pr_number,
            expected_count=pr_changed_files_count(pr_after),
        )
    )
    check_files(files)
    return (
        merge_pr(
            gh,
            repo,
            pr_number,
            head_sha=head_after,
            method=method,
            title=title,
            message=message,
        ),
        True,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="owner/name целевого репо")
    parser.add_argument("--pr", required=True, type=int, help="номер PR")
    parser.add_argument("--merge-method", default="squash", choices=["squash", "merge", "rebase"])
    parser.add_argument("--title", default="")
    parser.add_argument("--message", default="")
    parser.add_argument("--out", default="", help="куда писать JSON-результат")
    args = parser.parse_args(argv)

    token = os.environ.get("GH_TOKEN", "").strip()
    if not token:
        print("spec_merge: env GH_TOKEN не задан", file=sys.stderr)
        return 1
    gh = GitHub(token=token)

    result: dict[str, Any] = {
        "repo": args.repo,
        "pr": args.pr,
        "allowed_files": list(ALLOWED_DATA_FILES),
        "merged": False,
    }
    try:
        check_repo(args.repo)
        pr = get_pr(gh, args.repo, args.pr)
        if pr.get("state") != "open":
            result["reason"] = f"PR уже не открыт (state={pr.get('state')})"
            result["merged"] = bool(pr.get("merged"))
            result["already_merged"] = bool(pr.get("merged"))
        elif pr.get("merged"):
            result["merged"] = True
            result["already_merged"] = True
            result["reason"] = "PR уже смержен"
        else:
            check_pr_scope(pr, args.repo)
            head_sha = head_sha_of(pr)
            result["head_sha"] = head_sha
            files = file_names(
                changed_files(
                    gh,
                    args.repo,
                    args.pr,
                    expected_count=pr_changed_files_count(pr),
                )
            )
            result["files"] = files
            check_files(files)
            notes: list[str] = []
            data, rebase_attempted = merge_spec_pr(
                gh,
                args.repo,
                args.pr,
                head_sha=head_sha,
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
