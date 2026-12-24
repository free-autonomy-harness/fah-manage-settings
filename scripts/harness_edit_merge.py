#!/usr/bin/env python3
"""P-H2.7c: доверенный merger meta-edit PR (admin-путь).

Зачем: мета-редактор (`core / harness-edit`) только создаёт PR в
work-репозитории и **не** merge'ит его. Merge выполняет этот процесс — он
живёт в репозитории доверенных настроек, куда у ворка агента нет пути.

Двойной гейт (обе части обязательны):

1. независимый LLM-ревьюер в `fah-verify` поставил check run
   `meta-review` на **head SHA** этого PR с conclusion `success`, причём
   check run создан **строго его GitHub App** (id передаётся merger'у через
   `--review-app-id`; чужой/анонимный check run вердиктом не считается);
2. этот merger: PR несёт label `harness:meta-edit`, меняет ровно один файл
   из allow-list мета-редактора (literal exact path, textual-правка
   существующего обычного файла), kill switch `HARNESS_META_EDIT_PAUSE`
   не выключен.

Ветка в `main` закрыта branch protection, поэтому merge идёт admin-токеном
(у Admin App есть `Administration: write`, а в целевых репо
`enforce_admins=false`). Обход защиты допустим только для allow-list
компонента базового харнеса — guard это проверяет.

Fail-closed: любой сбой (нет label, не тот файл/статус/патч, нет/неуспешный
или неаутентифицированный review, неизвестное состояние kill switch,
конфликт без успешного rebase, rebase без свежего ревью на новом head) —
merge не выполняется, причина уходит в stderr и в JSON-лог (step summary).

After rebase (update-branch) старый вердикт НЕ переносится: нужен свежий
trusted check run ровно на новом head SHA. Merger сам ревьюера не
dispatch'ит — он отклоняет merge с понятной ошибкой, и оператор
перезапускает `meta-review` на новом SHA, затем повторяет merge.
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

from fah_config import canonical_repo  # noqa: E402
from gh import GitHub, GitHubError  # noqa: E402

# Allow-list P-H2.5 (те же компоненты, что и у мета-редактора в core).
# Только literal exact paths относительно корня target-репозитория (именно
# так их отдаёт GitHub PR files API). Никакой нормализации/алиасов:
# `work/`-префикс, backslash, лишние слэши и whitespace — это другие пути.
ALLOWED_FILES = frozenset({"scripts/prompt.md", "memory/playbook.md"})
PR_LABEL = "harness:meta-edit"
CHECK_NAME = "meta-review"
PAUSE_VARIABLE = "HARNESS_META_EDIT_PAUSE"
DEFAULT_REPO = canonical_repo("work")

# M-02: target repo разрешён только из allow-list (deny by default).
ALLOWED_REPOS = frozenset({DEFAULT_REPO})

# M-04: meta-edit merge допустим только в эту base-ветку.
BASE_REF = "main"

# B-03: допустимые статусы diff entry (files API). Всё прочее (removed,
# renamed, changed, copied, unchanged) — reject; rename/copy дополнительно
# ловится по `previous_filename`.
ALLOWED_STATUSES = frozenset({"added", "modified"})
# B-03: маркеры в patch, означающие «это не textual-правка содержимого
# обычного файла» (mode-only, symlink/submodule, rename/copy, binary).
BAD_PATCH_MARKERS = (
    "new file mode",
    "deleted file mode",
    "old mode ",
    "new mode ",
    "rename from ",
    "rename to ",
    "copy from ",
    "copy to ",
    "similarity index",
    "dissimilarity index",
    "GIT binary patch",
)

# Пагинация: guard не имеет права полагаться на «первой страницы хватит».
# Капы — fail-closed защита от бесконечного цикла на некорректном payload.
MAX_FILES_PAGES = 40  # GitHub отдаёт максимум 3000 файлов PR
MAX_CHECK_RUN_PAGES = 50


class HarnessEditMergeError(RuntimeError):
    """Guard-отказ: merge запрещён."""


# --------------------------------------------------------------------- guards
def normalize_path(raw: str) -> str:
    """Валидировать literal path (без какой-либо нормализации).

    Путь должен совпадать с тем, что отдаёт GitHub PR files API, символ в
    символ: без strip, без замены backslash, без схлопывания `//`/`./` и
    без снятия префиксов. Всё, что не является аккуратным относительным
    путём, — reject (fail-closed), а не «приведение к канону».
    """
    path = str(raw or "")
    if path != path.strip():
        raise HarnessEditMergeError(f"unsafe file path {raw!r}")
    if "\\" in path:
        raise HarnessEditMergeError(f"unsafe file path {raw!r}")
    if path.startswith("/") or path.startswith("./"):
        raise HarnessEditMergeError(f"unsafe file path {raw!r}")
    parts = path.split("/")
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise HarnessEditMergeError(f"unsafe file path {raw!r}")
    return path


def check_files(files: list[str]) -> str:
    """Guard: ровно один RAW путь из allow-list мета-редактора.

    Никакой дедупликации: два разных реальных файла — это два файла, даже
    если какая-нибудь нормализация свела бы их к одному имени.
    """
    if not files:
        raise HarnessEditMergeError("PR пустой — нечего мержить")
    if len(files) != 1:
        raise HarnessEditMergeError(
            "meta-edit должен менять ровно один файл из allow-list "
            f"({', '.join(sorted(ALLOWED_FILES))}), а меняет {len(files)}: "
            f"{', '.join(files)}"
        )
    target = normalize_path(files[0])
    if target not in ALLOWED_FILES:
        raise HarnessEditMergeError(
            f"файл {target!r} вне allow-list мета-редактора "
            f"({', '.join(sorted(ALLOWED_FILES))}) — merge запрещён"
        )
    return target


def check_file_entries(files: list[dict[str, Any]]) -> str:
    """Guard B-03: проверка статуса/патча diff entry из files API.

    Разрешена ровно одна textual-правка обычного файла по точному пути:
    - `status` только `added`/`modified` (удаление, rename, copy, changed —
      reject; rename/copy дополнительно ловится по `previous_filename`);
    - `previous_filename` отсутствует;
    - `patch` существует и не пуст (mode-only / symlink / submodule /
      binary diff GitHub отдаёт без patch — это reject);
    - в patch нет маркеров mode-change/rename/copy/binary.
    """
    if not files:
        raise HarnessEditMergeError("PR пустой — нечего мержить")
    if len(files) != 1:
        raise HarnessEditMergeError(
            f"PR должен содержать ровно один diff entry, а содержит {len(files)}"
        )
    entry = files[0]
    name = str(entry.get("filename") or "")
    status = str(entry.get("status") or "")
    if status not in ALLOWED_STATUSES:
        raise HarnessEditMergeError(
            f"файл {name!r}: статус {status or '?'!r} не поддерживается "
            f"(только {', '.join(sorted(ALLOWED_STATUSES))}) — merge запрещён"
        )
    previous = entry.get("previous_filename")
    if previous:
        raise HarnessEditMergeError(
            f"файл {name!r} имеет previous_filename={previous!r} "
            "(rename/copy) — merge запрещён"
        )
    patch = entry.get("patch")
    if not isinstance(patch, str) or not patch.strip():
        raise HarnessEditMergeError(
            f"файл {name!r}: GitHub не отдал patch (mode-only / symlink / "
            "submodule / binary?) — merge запрещён"
        )
    for marker in BAD_PATCH_MARKERS:
        if marker in patch:
            raise HarnessEditMergeError(
                f"файл {name!r}: patch содержит маркер {marker!r} — "
                "это не textual-правка содержимого, merge запрещён"
            )
    return name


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


def check_pr_scope(pr: dict[str, Any], repo: str, base_ref: str = BASE_REF) -> None:
    """Guard M-04: PR принадлежит target repo, его base — ожидаемая ветка.

    Запрещает: PR в другом репозитории (coincidental allow-list path), PR в
    побочную ветку и форк-PR (head repo не совпадает с base repo).
    """
    base = pr.get("base") or {}
    head = pr.get("head") or {}
    base_repo = str((base.get("repo") or {}).get("full_name") or "")
    head_repo = str((head.get("repo") or {}).get("full_name") or "")
    if base_repo.casefold() != str(repo).casefold():
        raise HarnessEditMergeError(
            f"base repo PR ({base_repo or 'неизвестно'}) не совпадает с "
            f"target {repo!r} — merge запрещён"
        )
    if head_repo.casefold() != str(repo).casefold():
        raise HarnessEditMergeError(
            f"head PR из другого репозитория ({head_repo or 'неизвестно'}) — "
            "форк/чужой PR, merge запрещён"
        )
    if str(base.get("ref") or "") != base_ref:
        raise HarnessEditMergeError(
            f"meta-edit merge разрешён только в {base_ref!r}, "
            f"а не в {base.get('ref')!r}"
        )


# ------------------------------------------------------------------ API-пробы
def changed_files(
    gh: Any, repo: str, pr_number: int, expected_count: int | None = None
) -> list[dict[str, Any]]:
    """Файлы PR (с patch, если GitHub его отдаёт), все страницы.

    GitHub пагинирует этот endpoint (максимум 100 на страницу, 3000 файлов
    на PR), поэтому guard читает страницы до конца. Если известно заявленное
    PR число изменённых файлов (`changed_files` из PR payload) — сверяем:
    расхождение означает неполный список → fail-closed.
    """
    out: list[dict[str, Any]] = []
    page = 1
    while True:
        data = gh.get(
            f"/repos/{repo}/pulls/{pr_number}/files?per_page=100&page={page}"
        ) or []
        if not isinstance(data, list):
            raise HarnessEditMergeError("GitHub вернул не список файлов PR")
        out.extend(item for item in data if isinstance(item, dict))
        if len(data) < 100:
            break
        page += 1
        if page > MAX_FILES_PAGES:
            raise HarnessEditMergeError(
                "список файлов PR не уместился в лимит страниц — merge запрещён"
            )
    if expected_count and int(expected_count) != len(out):
        raise HarnessEditMergeError(
            f"неполный список файлов PR: API={len(out)}, PR={int(expected_count)} "
            "— merge запрещён"
        )
    return out


def _patch_signed_lines(patch: str, sign: str) -> list[str]:
    """Строки patch с данным знаком; заголовки `---`/`+++` не теряют контент.

    В patch из files API заголовков `--- a/...` / `+++ b/...` нет (только
    hunks), но на случай их появления отбрасываем ТОЛЬКО точные формы
    заголовка (три знака, дальше пробел или /), а не любые строки с тремя
    знаками подряд — иначе реальная добавленная строка с контентом `++x`
    была бы потеряна.
    """
    header = sign * 3
    out: list[str] = []
    for line in patch.splitlines():
        if not line.startswith(sign):
            continue
        if line.startswith(header) and (len(line) == 3 or line[3] in " /"):
            continue
        out.append(line)
    return out


def diff_fingerprint(files: list[dict[str, Any]]) -> str:
    """Отпечаток изменения (added/removed строки), без контекста.

    ТЕХНИЧЕСКАЯ детерминанта после rebase, НЕ примитив авторизации (B-05):
    свежий trusted verdict на новом head SHA требуется всегда, fingerprint
    лишь дополнительно ловит «содержимое правки поменялось».

    Строки длиной-префиксованы, чтобы `a` + `b` и `a|b` давали разный
    отпечаток (delimiter-коллизии `|` больше нет).
    """
    chunks: list[str] = []
    for item in sorted(files, key=lambda f: str(f.get("filename") or "")):
        name = normalize_path(str(item.get("filename") or ""))
        patch = str(item.get("patch") or "")
        added = _patch_signed_lines(patch, "+")
        removed = _patch_signed_lines(patch, "-")
        chunks.append(
            f"{name}\n+{len(added)}:" + "|".join(added)
            + f"\n-{len(removed)}:" + "|".join(removed)
        )
    digest = hashlib.sha256("\n".join(chunks).encode("utf-8")).hexdigest()
    return digest


def review_verdict(
    gh: Any,
    repo: str,
    head_sha: str,
    check_name: str = CHECK_NAME,
    expected_app_id: int = 0,
) -> tuple[bool, str, dict[str, Any]]:
    """Проверить check run ревьюера на head SHA (B-01: аутентификация по App).

    Возвращает (ok, причина, check_run). Fail-closed:

    - `expected_app_id` не настроен (<= 0) → исключение: вердикт нельзя
      аутентифицировать, merge запрещён;
    - читаются ВСЕ страницы check runs (per_page=100&page=N);
    - вердикт берётся только из runs, у которых `name` == check_name,
      `app.id` == expected reviewer App id и `head_sha` строго равен
      проверяемому SHA (пустой/чужой head_sha — не вердикт);
    - при нескольких runs trusted App на этом SHA решает последний по `id`;
    - отсутствие runs, незавершённый статус или conclusion != success —
      merge запрещён.
    """
    if not head_sha:
        raise HarnessEditMergeError(
            "review_verdict: пустой head SHA — проверять нечего, merge запрещён"
        )
    app_id = int(expected_app_id or 0)
    if app_id <= 0:
        raise HarnessEditMergeError(
            "expected reviewer App ID не настроен — вердикт ревьюера нельзя "
            "аутентифицировать (нужен --review-app-id), merge запрещён"
        )
    runs: list[dict[str, Any]] = []
    page = 1
    while True:
        try:
            data = gh.get(
                f"/repos/{repo}/commits/{head_sha}/check-runs"
                f"?check_name={check_name}&filter=all&app_id={app_id}"
                f"&per_page=100&page={page}"
            ) or {}
        except GitHubError as exc:
            return (
                False,
                f"не удалось прочитать check runs ({exc.status}): Admin App нужен "
                "Checks: read на целевом репо",
                {},
            )
        if not isinstance(data, dict):
            return False, "GitHub вернул неожиданный payload check runs", {}
        page_runs = data.get("check_runs") or []
        if not isinstance(page_runs, list):
            return False, "GitHub вернул неожиданный payload check runs", {}
        runs.extend(run for run in page_runs if isinstance(run, dict))
        if len(page_runs) < 100:
            break
        page += 1
        if page > MAX_CHECK_RUN_PAGES:
            return False, "слишком много страниц check runs — merge запрещён", {}

    matched = [
        run
        for run in runs
        if str(run.get("name") or "") == check_name
        and int((run.get("app") or {}).get("id") or 0) == app_id
        and str(run.get("head_sha") or "") == head_sha
    ]
    if not matched:
        return (
            False,
            f"check run {check_name!r} от reviewer App {app_id} на head "
            f"{head_sha[:12]} не найден — ревью не проходило (или verdict "
            "создан чужим App/на другом SHA)",
            {},
        )
    latest = max(matched, key=lambda run: int(run.get("id") or 0))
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
    return True, f"check run {check_name!r} = success (reviewer App {app_id})", latest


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


def _parse_switch_value(value: str, *, source: str) -> bool:
    """Строгое значение kill switch: только 'true'/'false', мусор = пауза."""
    text = str(value or "").strip().lower()
    if text == "true":
        return True
    if text == "false":
        return False
    print(
        f"harness_edit_merge: kill switch {source}: невалидное значение "
        f"{value!r} — трактую как паузу (fail-closed)",
        file=sys.stderr,
    )
    return True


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

    Строгие значения: только ``true``/``false`` (после strip+lower); всё
    остальное — пауза + лог. Отсутствие переменной = «не на паузе».

    Fail-closed (M-01): ошибка чтения переменной целевого репо запрещает
    merge, ЕСЛИ trusted-переменная уже не говорит однозначное «пауза».
    Явное «false» паузой не является и неизвестное состояние целевого репо
    не отменяет — merge остаётся запрещённым.
    """
    sources: list[str] = []
    paused = False
    explicit_given = explicit_value is not None and str(explicit_value).strip()
    if explicit_given:
        value = str(explicit_value).strip()
        sources.append(f"workflow variable={value!r}")
        paused = _parse_switch_value(value, source="workflow variable") or paused
    try:
        repo_value = repo_variable(gh, repo, variable)
    except HarnessEditMergeError as exc:
        if explicit_given and paused:
            # Trusted-источник уже однозначно говорит «пауза»; нечитаемая
            # переменная целевого репо её не отменяет (но остаётся в логе).
            # Важно: явное «false» сюда не попадает — неизвестное состояние
            # целевого репо при «false» в настройках запрещает merge (M-01).
            sources.append(f"repo variable {repo}/{variable}: не прочитана ({exc})")
            return True, "; ".join(sources)
        raise HarnessEditMergeError(
            f"состояние kill switch {variable!r} неизвестно ({exc}) — merge запрещён; "
            "выдайте Admin App право Variables или задайте переменную в репозитории настроек"
        ) from exc
    if repo_value is None:
        sources.append(f"repo variable {repo}/{variable}: не задана")
    else:
        value = repo_value.strip()
        sources.append(f"repo variable {repo}/{variable}={value!r}")
        paused = (
            _parse_switch_value(repo_value, source=f"repo variable {repo}/{variable}")
            or paused
        )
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
            "независимого ревью (check run `meta-review` от App ревьюера) и всех",
            "guard'ов. Если причина — rebase: перезапустите meta-review на новом",
            "head SHA и повторите merge.",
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
    review_app_id: int = 0,
    notes: list[str] | None = None,
) -> dict[str, Any]:
    """Проверить все гейты и (если всё зелёное) слить meta-edit PR.

    `review_app_id` — числовой id GitHub App независимого ревьюера (verify):
    без него вердикт не аутентифицируется и merge запрещён (B-01).
    """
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

    # Гейт 1.5 (M-04): PR принадлежит target repo, base — main, не форк.
    check_pr_scope(pr, repo)

    # Гейт 2: ровно один файл из allow-list + textual-правка обычного файла.
    files = changed_files(
        gh, repo, pr_number, expected_count=_pr_changed_files_count(pr)
    )
    file_names = [str(item.get("filename") or "") for item in files]
    result["files"] = file_names
    result["file"] = check_files(file_names)
    check_file_entries(files)
    fingerprint = diff_fingerprint(files)

    # Гейт 3: независимый review на head SHA, аутентифицированный по App.
    ok, reason, _run = review_verdict(
        gh, repo, head_sha, check_name=check_name, expected_app_id=review_app_id
    )
    result["review"] = reason
    if not ok:
        raise HarnessEditMergeError(reason)

    # M-01/M-05: перечитать kill switch непосредственно перед merge — он мог
    # включиться, пока читались файлы и вердикт.
    paused_again, pause_source_again = pause_state(
        gh, repo, variable=pause_variable, explicit_value=pause_value
    )
    result["pause_source"] = pause_source_again
    if paused_again:
        result["paused"] = True
        result["reason"] = (
            f"kill switch {pause_variable} включился перед merge: {pause_source_again}"
        )
        comment_on_pr(
            gh,
            repo,
            pr_number,
            _comment_body(result["reason"], repo=repo, pr_number=pr_number),
        )
        return result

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
        if not head_after:
            result["reason"] = "после rebase у PR нет head SHA"
            return result
        # Kill switch мог включиться за время rebase (до 120 с) — перечитываем.
        paused_rebase, pause_source_rebase = pause_state(
            gh, repo, variable=pause_variable, explicit_value=pause_value
        )
        result["pause_source"] = pause_source_rebase
        if paused_rebase:
            result["paused"] = True
            result["reason"] = (
                f"kill switch {pause_variable} включился после rebase: "
                f"{pause_source_rebase}"
            )
            comment_on_pr(
                gh,
                repo,
                pr_number,
                _comment_body(result["reason"], repo=repo, pr_number=pr_number),
            )
            return result
        files_after = changed_files(
            gh, repo, pr_number, expected_count=_pr_changed_files_count(pr_after)
        )
        names_after = [str(item.get("filename") or "") for item in files_after]
        result["files"] = names_after
        result["file"] = check_files(names_after)
        check_file_entries(files_after)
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
        # B-05: старый вердикт не переносится на новый head SHA. Нужен свежий
        # trusted check run ровно на новом SHA. Merger ревьюера не dispatch'ит
        # — отклоняем merge с понятной ошибкой: оператор перезапускает
        # meta-review на новом head и повторяет merge.
        ok_after, reason_after, _run_after = review_verdict(
            gh, repo, head_after, check_name=check_name, expected_app_id=review_app_id
        )
        if not ok_after:
            result["reason"] = (
                f"после rebase нужен новый review на {head_after[:12]}: {reason_after}"
            )
            comment_on_pr(
                gh,
                repo,
                pr_number,
                _comment_body(result["reason"], repo=repo, pr_number=pr_number),
            )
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


def _pr_changed_files_count(pr: dict[str, Any]) -> int | None:
    """Заявленное PR число изменённых файлов (None, если GitHub не отдал)."""
    value = pr.get("changed_files")
    try:
        count = int(value)
    except (TypeError, ValueError):
        return None
    return count if count >= 0 else None


def _parse_app_id(raw: str | None, *, flag: str) -> int:
    """Числовой App id из CLI; пусто → 0 (fail-closed дальше по цепочке)."""
    text = str(raw or "").strip()
    if not text:
        return 0
    try:
        value = int(text, 10)
    except ValueError as exc:
        raise HarnessEditMergeError(f"{flag}: не число: {raw!r}") from exc
    return value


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
    parser.add_argument(
        "--review-app-id",
        default="",
        help="числовой GitHub App ID независимого ревьюера (verify) — "
        "аутентификация check run meta-review",
    )
    parser.add_argument(
        "--manage-app-id",
        default="",
        help="числовой GitHub App ID merger'а — для проверки, что reviewer "
        "и merger заведомо разные App",
    )
    parser.add_argument("--out", default="", help="куда писать JSON-результат")
    args = parser.parse_args(argv)

    # M-02: target repo — deny by default, только из allow-list.
    if args.repo not in ALLOWED_REPOS:
        parser.error(
            f"repo {args.repo!r} не входит в allow-list target repo "
            f"({', '.join(sorted(ALLOWED_REPOS))})"
        )

    try:
        review_app_id = _parse_app_id(args.review_app_id, flag="--review-app-id")
        manage_app_id = _parse_app_id(args.manage_app_id, flag="--manage-app-id")
    except HarnessEditMergeError as exc:
        print(f"harness_edit_merge: {exc}", file=sys.stderr)
        return 1
    if review_app_id <= 0:
        print(
            "harness_edit_merge: --review-app-id не задан — вердикт ревьюера "
            "нельзя аутентифицировать, merge запрещён (B-01)",
            file=sys.stderr,
        )
        return 1
    if manage_app_id and manage_app_id == review_app_id:
        print(
            "harness_edit_merge: --review-app-id совпадает с --manage-app-id — "
            "reviewer и merger должны быть разными App (B-01/M-03)",
            file=sys.stderr,
        )
        return 1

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
            review_app_id=review_app_id,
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
    # n-01: kill switch — намеренная остановка, а не сбой: отдельный exit
    # code, чтобы в CI было видно, что merge не выполнялся (merge в любом
    # случае запрещён).
    return 3 if result.get("paused") else 1


if __name__ == "__main__":
    raise SystemExit(main())
