#!/usr/bin/env python3
"""Доверенный merge kernel PR (core) после независимого AI-review.

Зачем: PR в fah-core, задевающий kernel-пути (guard/verify/publish/...),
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
   SHA + нативный check (по умолчанию ``test``) = success;
   отдельный строгий сценарий target-register (ветка
   ``harness/target-register/<alias>``) создаётся вне publish и вместо этих
   artifact-статусов требует native ``test`` + независимый meta-review +
   ровно один файл ``targets/<alias>.yml``; обычные kernel PR это не ослабляет;
4. kill switches ``HARNESS_META_EDIT_PAUSE`` и ``HARNESS_PAUSED`` не включены
   (в репозитории настроек И в целевом репозитории; fail-closed на ошибке
   чтения);
5. immune-пути ``manage-settings/`` и ``verify/``: при
   ``immune_review.enabled=false`` в fah.config.yml — прежний hard ban;
   при ``enabled=true`` (default) hard ban снят, но immune-touching PR
   мержится только с approve панели Harness² на exact head: тот же
   meta-review check run success (reviewer App + fah-verify details_url) +
   ровно одна строка ``Immune verdict: approve`` в metadata-блоке summary
   ДО ``diff_truncated:``. Reject/отсутствие/несколько строк — deferral
   (retryable, без terminal reject). Проверка повторяется после rebase на
   новом head;
6. terminal give-up: ни PR, ни связанная queue-issue не помечены лейблом
   ``harness:give-up``. Проверяются PR-лейблы, явная issue (``--issue`` /
   ``--issue-repo``) и issue из ветки ``harness/issue-<N>``; для
   target-register явная issue приходит в dispatch payload. Проверка —
   fail-closed (непрочитанные лейблы = отказ) и повторяется перед merge,
   перед ``repository_dispatch meta-review`` после rebase и перед
   повторным merge: лейбл, поставленный пока шли гейты, тоже останавливает
   слияние. Это же покрывает strict target-register сценарий (п.3).

Multi-file PR разрешены: kernel-правки по определению многофайловые. После
rebase при неизменном содержимом diff (fingerprint added/removed строк) merge
продолжается по обычным гейтам. Если содержимое изменилось, старый вердикт
ревьюера неприменим: merger сам dispatch'ит ``meta-review`` в fah-verify
(``repository_dispatch``, payload ``repo``/``pr``/``head_sha``) и ждёт свежий
check run ``meta-review`` на новом head (``--review-wait-seconds``, default
20 минут). success от reviewer App → merge продолжается; failure/reject/timeout
или недоступный dispatch (403/404) → merge отклоняется с комментарием
(fail-closed).

После успешного merge запускается быстрый post-merge selftest на merge-коммите
(dispatch ``core / selftest`` в fah-core, ``mode=fast``, ``ref=<merge SHA>``):

* success → merge остаётся;
* failure → ``HARNESS_PAUSED=true`` + revert merge-коммита (revert-ветка →
  PR → admin merge; при невозможности PR-merge — прямой push revert'а);
* timeout / selftest недоступен / revert не удался → fail-closed:
  ``HARNESS_PAUSED=true`` (best effort), явная ошибка, exit code 4; никакого
  тихого продолжения.

Actor-гейт живёт в workflow (manual — только ``HARNESS_OPERATOR``, automatic —
``free-autonomy-harness-bot[bot]``), как в harness-edit-merge.
"""
from __future__ import annotations

import argparse
import errno
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Any

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fah_config import canonical_repo  # noqa: E402
from gh import GitHub, GitHubError  # noqa: E402
import harness_config as hc  # noqa: E402
from review_stream_dispatch import (  # noqa: E402
    select_review_stream,
    stream_payload_fields,
)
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

DEFAULT_REPO = canonical_repo("core")
# M-02-стиль: target repo — deny by default, только fah-core.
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
DEFAULT_VERIFY_REPO = canonical_repo("verify")
VERIFY_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
# Ожидание свежего meta-review на новом head после rebase (секунд).
DEFAULT_REVIEW_WAIT_SECONDS = 1200.0
DEFAULT_REVIEW_POLL_SECONDS = 15.0

# Финализация queue-issue после успешного kernel merge. Метки terminal-состояния
# снимаем явно: `Closes` в PR закрывает issue, но не приводит его label-состояние
# к `harness:done`.
DONE_ISSUE_LABEL = "harness:done"
# Terminal-лейбл safe exit (#200): issue/PR с этим лейблом не мерджится и не
# диспатчится дальше — агент осознанно сдался по нетранзиентной причине.
GIVE_UP_LABEL = "harness:give-up"
BRANCH_ISSUE_RE = re.compile(r"^harness/issue-(\d+)(?:-|$)")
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
# Декларативная секция immune_review (зеркало fah-verify / merger-контракта):
# enabled=true (default) — hard ban по immune-путям снят, но merge требует
# approve панели Harness² на exact head; enabled=false — прежний hard ban.
IMMUNE_REVIEW_CONFIG_FILE = Path(__file__).resolve().parents[1] / "fah.config.yml"
# fah.config.yml — оператор-локальный доверенный конфиг; лимит выровнен
# с harness_config.MAX_FILE_BYTES (256 КиБ).
MAX_CONFIG_FILE_BYTES = hc.MAX_FILE_BYTES
METADATA_END_MARKER = "diff_truncated:"
IMMUNE_VERDICT_RE = re.compile(r"^Immune verdict: (approve|reject)$", re.MULTILINE)
# Отложенный immune-гейт (зеркало merger-контракта): не terminal reject и не
# silent pass, а retryable deferral до approve панели Harness² на exact head.
IMMUNE_RETRYABLE_MARKER = "merge отложен (retryable)"
IMMUNE_RETRYABLE_MARKERS = (
    IMMUNE_RETRYABLE_MARKER,
    "immune-панель",
)

MAX_CHECK_RUN_PAGES = 50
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


def _read_immune_config_text(path: Path) -> str:
    """Прочитать fah.config.yml с лимитом байт (symlink-follow допустим)."""
    with path.open("rb") as fh:
        raw = fh.read(MAX_CONFIG_FILE_BYTES + 1)
    if len(raw) > MAX_CONFIG_FILE_BYTES:
        raise OSError(
            errno.EFBIG,
            f"config too large (> {MAX_CONFIG_FILE_BYTES} bytes; fail-closed): {path}",
        )
    return raw.decode("utf-8")


def _immune_review_enabled() -> bool:
    """``immune_review.enabled`` из fah.config.yml (default true).

    Секция опциональна; отсутствие файла/секции = default true. Присутствующая
    секция обязана быть mapping с единственным ключом ``enabled`` (bool):
    мусор — fail-closed ошибка (не тихий выбор режима).
    """
    try:
        doc = yaml.safe_load(_read_immune_config_text(IMMUNE_REVIEW_CONFIG_FILE))
    except FileNotFoundError:
        return True
    except (OSError, yaml.YAMLError) as exc:
        raise KernelMergeError(
            f"immune_review: cannot read {IMMUNE_REVIEW_CONFIG_FILE}: {exc}"
        ) from exc
    if not isinstance(doc, dict) or doc.get("immune_review") is None:
        return True
    section = doc.get("immune_review")
    if not isinstance(section, dict) or set(section) - {"enabled"}:
        raise KernelMergeError(
            "immune_review: section must be a mapping with only 'enabled'"
        )
    if "enabled" not in section:
        return True
    enabled = section["enabled"]
    if not isinstance(enabled, bool):
        raise KernelMergeError(
            f"immune_review: enabled must be a boolean, got {enabled!r}"
        )
    return enabled


def immune_offenders(files: list[str]) -> list[str]:
    """Отсортированные immune-пути среди files (пустой список — не immune PR)."""
    offenders: list[str] = []
    for name in files or []:
        norm = normalize_path(name)
        lowered = norm.lower()
        if lowered in IMMUNE_PATH_EXACT or any(
            lowered.startswith(prefix) for prefix in IMMUNE_PATH_PREFIXES
        ):
            offenders.append(norm)
    return sorted(offenders)


def _review_output_texts(run: dict[str, Any]) -> tuple[str, str]:
    output = run.get("output")
    if not isinstance(output, dict):
        return "", ""
    return str(output.get("title") or ""), str(output.get("summary") or "")


def _review_immune_verdict(run: dict[str, Any]) -> str:
    """``Immune verdict`` из metadata-блока summary (ДО ``diff_truncated:``).

    Контракт fah-verify ``_publish``: ровно одна строка
    ``Immune verdict: approve|reject`` в metadata-блоке. Причины после маркера
    недоверенны и вердиктом не считаются. Нет строки/несколько/битая — ``""``
    (unavailable: панель не подтверждала вердикт; fail-closed — не approve).
    """
    _, summary = _review_output_texts(run)
    marker = summary.find(METADATA_END_MARKER)
    if marker < 0:
        return ""
    matches = IMMUNE_VERDICT_RE.findall(summary[:marker])
    if len(matches) != 1:
        return ""
    return str(matches[0])


def _review_run_id(run: dict[str, Any]) -> int:
    try:
        return int(run.get("id") or 0)
    except (TypeError, ValueError):
        return 0


def _review_app_id(run: dict[str, Any]) -> int:
    try:
        return int((run.get("app") or {}).get("id") or 0)
    except (TypeError, ValueError):
        return 0


def _review_details_url_ok(url: str, verify_repo: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(str(url or ""))
    except ValueError:
        return False
    if parsed.scheme != "https" or parsed.netloc.casefold() != "github.com":
        return False
    prefix = f"/{verify_repo}/actions/runs/"
    if not parsed.path.startswith(prefix):
        return False
    run_id = parsed.path[len(prefix):]
    return bool(run_id) and run_id.isdigit() and int(run_id) > 0


def _immune_panel_approval(
    run: dict[str, Any] | None,
    *,
    head_sha: str,
    review_app_id: int,
    verify_repo: str,
) -> tuple[bool, str]:
    """Панель Harness² подтвердила approve на exact head?

    Привязка — тот же контракт, что у meta-review success: check run
    ``meta-review`` от reviewer App, exact head SHA, completed success,
    fah-verify details_url (уже проверено ``review_verdict``) + ровно одна
    строка ``Immune verdict: approve`` в metadata-блоке summary. Reject/
    отсутствие/недоступность панели — НЕ approve (deferral, retryable).
    """
    if (
        not isinstance(run, dict)
        or str(run.get("status") or "") != "completed"
        or str(run.get("conclusion") or "") != "success"
        or str(run.get("head_sha") or "") != head_sha
        or _review_app_id(run) != review_app_id
        or not _review_details_url_ok(str(run.get("details_url") or ""), verify_repo)
    ):
        return False, "immune_verdict=unavailable"
    verdict = _review_immune_verdict(run)
    if verdict == "approve":
        return True, "approve"
    return False, f"immune_verdict={verdict or 'unavailable'} (check id={_review_run_id(run)})"


def check_immune_paths(files: list[str]) -> None:
    """Гейт при immune_review.enabled=false: hard ban immune-путей."""
    if not files:
        raise KernelMergeError("PR пустой — нечего мержить")
    offenders = immune_offenders(files)
    if offenders:
        raise KernelMergeError(
            "PR затрагивает immune-пути (manage-settings/verify): "
            + ", ".join(offenders)
            + " — merge запрещён"
        )


def evaluate_immune_paths(files: list[str], result: dict[str, Any]) -> list[str]:
    """Гейт (e): immune-пути с учётом immune_review.enabled.

    enabled=false → прежний hard ban. enabled=true (default) → hard ban снят,
    возвращает отсортированный список immune-путей: merge-путь обязан
    потребовать approve панели Harness² на exact head. Пустой список = не
    immune PR (результат не мутируется).
    """
    if not files:
        raise KernelMergeError("PR пустой — нечего мержить")
    offenders = immune_offenders(files)
    if not offenders:
        return []
    if not _immune_review_enabled():
        raise KernelMergeError(
            "PR затрагивает immune-пути (manage-settings/verify): "
            + ", ".join(offenders)
            + " — merge запрещён"
        )
    result["immune_touch"] = True
    result["immune_paths"] = offenders
    return offenders


def check_branch(pr: dict[str, Any]) -> str:
    head = pr.get("head") or {}
    ref = str(head.get("ref") or "")
    if not BRANCH_RE.fullmatch(ref) and not TARGET_REGISTER_BRANCH_RE.fullmatch(ref):
        raise KernelMergeError(
            f"ветка {ref!r} не похожа на harness/issue-* или "
            "harness/target-register/<alias> — merge запрещён"
        )
    return ref


def target_register_alias(pr: dict[str, Any]) -> str | None:
    """Alias автоматически регистрируемого target'а (None для обычного kernel PR)."""
    ref = str((pr.get("head") or {}).get("ref") or "")
    match = TARGET_REGISTER_BRANCH_RE.fullmatch(ref)
    return match.group(1) if match else None


def _has_give_up_label(raw_labels: Any) -> bool:
    """Есть ли среди лейблов (dict со строкой ``name`` или голые строки) give-up."""
    if not isinstance(raw_labels, list):
        return False
    wanted = GIVE_UP_LABEL.lower()
    for item in raw_labels:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip().lower()
        elif isinstance(item, str):
            name = item.strip().lower()
        else:
            continue
        if name == wanted:
            return True
    return False


def branch_issue_number(pr: dict[str, Any]) -> int:
    """Номер issue из ветки ``harness/issue-<N>...`` (0 — не task-ветка)."""
    ref = str((pr.get("head") or {}).get("ref") or "")
    match = BRANCH_ISSUE_RE.match(ref)
    return int(match.group(1)) if match else 0


def assert_not_given_up(
    gh: Any,
    repo: str,
    pr_number: int,
    *,
    issue_number: int = 0,
    issue_repo: str = "",
) -> list[str]:
    """Fail-closed: PR и связанные issue НЕ помечены ``harness:give-up``.

    Перечитывает PR свежим GET (TOCTOU: лейбл могли поставить, пока шли
    гейты/ожидание review). Связанные issue: явная ``issue_number`` (в
    ``issue_repo`` или репозитории PR) и номер из ветки
    ``harness/issue-<N>``. Любая ошибка чтения или неожиданный payload —
    KernelMergeError: вызывающий обязан не мержить и не диспатчить.
    Возвращает проверенные ссылки вида ``owner/repo#N``.
    """
    effective_repo = str(issue_repo or "").strip() or repo
    if not VERIFY_REPO_RE.fullmatch(effective_repo):
        raise KernelMergeError(
            f"некорректный репозиторий issue {effective_repo!r} "
            "(ожидается owner/repo) — merge запрещён (fail-closed)"
        )
    try:
        pr = gh.get(f"/repos/{repo}/pulls/{pr_number}")
    except Exception as exc:  # noqa: BLE001 — fail-closed при любой ошибке чтения
        raise KernelMergeError(
            f"terminal give-up: не удалось перечитать PR {repo}#{pr_number} "
            f"для проверки лейблов ({exc}) — merge запрещён (fail-closed)"
        ) from exc
    if not isinstance(pr, dict):
        raise KernelMergeError(
            f"terminal give-up: GitHub вернул неожиданный payload PR "
            f"{repo}#{pr_number} — merge запрещён (fail-closed)"
        )
    if not isinstance(pr.get("labels"), list):
        raise KernelMergeError(
            f"terminal give-up: GitHub вернул неожиданный payload PR "
            f"{repo}#{pr_number} (нет списка labels) — "
            "merge запрещён (fail-closed)"
        )
    if _has_give_up_label(pr.get("labels")):
        raise KernelMergeError(
            f"PR {repo}#{pr_number} помечен {GIVE_UP_LABEL!r} "
            "(terminal give-up) — merge запрещён"
        )
    numbers: list[int] = []
    for candidate in (int(issue_number or 0), branch_issue_number(pr)):
        if candidate > 0 and candidate not in numbers:
            numbers.append(candidate)
    checked: list[str] = []
    for number in numbers:
        try:
            issue = gh.get(f"/repos/{effective_repo}/issues/{number}")
        except Exception as exc:  # noqa: BLE001 — fail-closed при любой ошибке чтения
            raise KernelMergeError(
                f"terminal give-up: не удалось прочитать лейблы issue "
                f"{effective_repo}#{number} ({exc}) — merge запрещён (fail-closed)"
            ) from exc
        if not isinstance(issue, dict) or not isinstance(issue.get("labels"), list):
            raise KernelMergeError(
                f"terminal give-up: GitHub вернул неожиданный payload issue "
                f"{effective_repo}#{number} (нет списка labels) — "
                "merge запрещён (fail-closed)"
            )
        if _has_give_up_label(issue.get("labels")):
            raise KernelMergeError(
                f"issue {effective_repo}#{number} помечена {GIVE_UP_LABEL!r} "
                "(terminal give-up) — merge запрещён"
            )
        checked.append(f"{effective_repo}#{number}")
    return checked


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
    """Combined status для SHA; для каждого context возвращаем новейший."""
    data = gh.get(f"/repos/{repo}/commits/{sha}/status") or {}
    if not isinstance(data, dict):
        raise KernelMergeError("GitHub вернул неожиданный payload combined status")
    latest: dict[str, dict[str, Any]] = {}
    for item in data.get("statuses") or []:
        if not isinstance(item, dict):
            continue
        context = str(item.get("context") or "")
        if not context:
            continue
        created = str(item.get("created_at") or "")
        current = latest.get(context)
        if current is None or str(current.get("created_at") or "") <= created:
            latest[context] = item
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
def evaluate_gates(
    gh: Any,
    repo: str,
    head_sha: str,
    *,
    review_app_id: int,
    native_check: str,
    require_verify_statuses: bool = True,
) -> tuple[bool, str, dict[str, Any], bool]:
    """Один проход по гейтам (a)+(c).

    Возвращает (ok, reason, details, terminal). ``terminal`` — неуспех, который
    не исправится ожиданием (status/check явно failure): ждать дальше смысла
    нет, нужен человек.
    """
    details: dict[str, Any] = {}
    pending: list[str] = []
    failed: list[str] = []

    if require_verify_statuses:
        statuses = latest_statuses(gh, repo, head_sha)
        for context in REQUIRED_STATUSES:
            state = str((statuses.get(context) or {}).get("state") or "missing")
            details[f"status:{context}"] = state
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
        status = str(run.get("status") or "")
        conclusion = str(run.get("conclusion") or "")
        details[f"check:{native_check}"] = f"{status}/{conclusion or '-'}"
        if status != "completed":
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
            require_verify_statuses=require_verify_statuses,
        )
        if ok or terminal:
            return ok, reason, details
        if time.monotonic() >= deadline:
            return False, f"таймаут ожидания гейтов ({int(timeout)}с): {reason}", details
        time.sleep(max(0.2, poll))


def dispatch_meta_review(
    gh: Any,
    verify_repo: str,
    repo: str,
    pr_number: int,
    head_sha: str,
) -> None:
    """Запросить свежий meta-review в fah-verify (repository_dispatch).

    Событие ``meta-review`` с client_payload ``repo``/``pr``/``head_sha``.
    Плюс опциональная metadata параллельных потоков ревью (схема владельца
    2026-12-17): свободный поток с наименьшим номером по live active
    meta-review runs; сбой API — dispatch без stream-полей (ревьюер
    выберет поток сам). Любая ошибка dispatch'а (403/404 — нет
    прав/репо недоступно, сеть) — KernelMergeError: вызывающий обязан
    fail-closed отклонить merge с понятным комментарием.
    """
    if not VERIFY_REPO_RE.fullmatch(verify_repo or ""):
        raise KernelMergeError(
            f"некорректный репозиторий ревьюера {verify_repo!r} (ожидается owner/repo)"
        )
    if not head_sha:
        raise KernelMergeError("dispatch meta-review: пустой head SHA — merge запрещён")
    stream, busy_streams, fallback_streams = select_review_stream(
        gh, verify_repo
    )
    client_payload: dict[str, Any] = {
        "repo": repo,
        "pr": int(pr_number),
        "head_sha": head_sha,
    }
    client_payload.update(
        stream_payload_fields(stream, busy_streams, fallback_streams)
    )
    payload = {
        "event_type": CHECK_NAME,
        "client_payload": client_payload,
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
        "commented": False,
        "labeled": False,
        "closed": False,
        "warnings": [],
    }
    warnings: list[str] = result["warnings"]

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
    wait_seconds: float = 2400.0,
    poll_interval: float = 15.0,
    issue_number: int = 0,
    issue_repo: str = "",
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

    # Гейт (f): terminal give-up — самым первым: сдавшаяся задача не
    # тратит время на гейты и никуда не диспатчится дальше.
    result["give_up_refs"] = assert_not_given_up(
        gh, repo, pr_number, issue_number=issue_number, issue_repo=issue_repo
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

    # Гейт (e): immune-пути (hard ban при enabled=false; при enabled=true —
    # immune_touch + обязательный approve панели Harness² на exact head);
    # для target-register — ещё строже, один manifest.
    files = changed_files(gh, repo, pr_number, expected_count=_pr_changed_files_count(pr))
    file_names = [str(item.get("filename") or "") for item in files]
    result["files"] = file_names
    immune_paths = evaluate_immune_paths(file_names, result)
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
        timeout=wait_seconds,
        poll=poll_interval,
        require_verify_statuses=not register_alias,
    )
    result["gates"] = details
    if not ok:
        result["reason"] = reason
        comment_on_pr(gh, repo, pr_number, _comment_body(reason, repo=repo, pr_number=pr_number))
        return result

    # Immune-touching PR: панель Harness² обязана подтвердить approve на
    # exact head тем же meta-review success (reviewer App + fah-verify
    # details_url + строка `Immune verdict: approve` в metadata-блоке).
    # Reject/отсутствие/недоступность — deferral (retryable), не terminal
    # reject и без merge.
    if immune_paths:
        review_ok, _review_reason, review_run = review_verdict(
            gh, repo, head_sha, check_name=CHECK_NAME, expected_app_id=review_app_id
        )
        panel_ok, panel_reason = _immune_panel_approval(
            review_run if review_ok else None,
            head_sha=head_sha,
            review_app_id=review_app_id,
            verify_repo=verify_repo,
        )
        result["immune_panel"] = {"verdict": panel_reason, "context": "before merge"}
        if not panel_ok:
            result["reason"] = (
                "immune-панель Harness² не подтвердила approve на exact head "
                f"{head_sha[:12]} ({panel_reason}) — {IMMUNE_RETRYABLE_MARKER}"
            )
            comment_on_pr(
                gh, repo, pr_number,
                _comment_body(result["reason"], repo=repo, pr_number=pr_number),
            )
            return result
        result["immune_verdict"] = "approve"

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

    # Свежий give-up непосредственно перед merge (TOCTOU): лейбл могли
    # поставить, пока ждали зелёные гейты.
    result["give_up_refs"] = assert_not_given_up(
        gh, repo, pr_number, issue_number=issue_number, issue_repo=issue_repo
    )

    pr = wait_until_mergeable(gh, repo, pr_number)
    mergeable_state = str(pr.get("mergeable_state") or "")
    result["mergeable_state"] = mergeable_state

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
            immune_paths_after = evaluate_immune_paths(names_after, result)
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
            # Give-up после rebase: перед dispatch'ем свежего meta-review
            # (и вообще перед любыми дальнейшими действиями) сдавшаяся
            # задача останавливается — review для неё не запрашиваем.
            result["give_up_refs"] = assert_not_given_up(
                gh, repo, pr_number,
                issue_number=issue_number, issue_repo=issue_repo,
            )
            if diff_fingerprint(files_after) != fingerprint:
                # Содержимое правки изменилось — старый вердикт неприменим.
                # Автоматически запрашиваем свежий meta-review на новом head
                # и ждём вердикт; dispatch недоступен / reject / timeout →
                # reject с комментарием (fail-closed, merge не выполняется).
                result["fingerprint_changed"] = True
                try:
                    dispatch_meta_review(gh, verify_repo, repo, pr_number, head_after)
                except KernelMergeError as exc:
                    result["meta_review_dispatched"] = False
                    result["reason"] = (
                        "после rebase изменилось содержимое правки; "
                        f"не удалось запросить свежий meta-review: {exc}"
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
                if immune_paths_after:
                    panel_ok, panel_reason = _immune_panel_approval(
                        _review_run,
                        head_sha=head_after,
                        review_app_id=review_app_id,
                        verify_repo=verify_repo,
                    )
                    result["immune_panel"] = {
                        "verdict": panel_reason, "context": "after rebase review",
                    }
                    if not panel_ok:
                        result["reason"] = (
                            "после rebase immune-панель Harness² не подтвердила "
                            f"approve на exact head {head_after[:12]} "
                            f"({panel_reason}) — {IMMUNE_RETRYABLE_MARKER}"
                        )
                        comment_on_pr(
                            gh, repo, pr_number,
                            _comment_body(
                                result["reason"], repo=repo, pr_number=pr_number
                            ),
                        )
                        return result
            ok, reason, details = wait_for_gates(
                gh,
                repo,
                head_after,
                review_app_id=review_app_id,
                native_check=native_check,
                timeout=wait_seconds,
                poll=poll_interval,
                require_verify_statuses=not register_alias_after,
            )
            result["gates"] = details
            if not ok:
                result["reason"] = f"после rebase гейты не зелёные: {reason}"
                comment_on_pr(gh, repo, pr_number, _comment_body(result["reason"], repo=repo, pr_number=pr_number))
                return result
            # Immune-пути на новом head (в т.ч. при неизменённом fingerprint,
            # когда свежий meta-review не диспатчился): панель Harness² обязана
            # дать approve именно на head_after.
            if immune_paths_after:
                review_ok, _review_reason, review_run = review_verdict(
                    gh, repo, head_after, check_name=CHECK_NAME,
                    expected_app_id=review_app_id,
                )
                panel_ok, panel_reason = _immune_panel_approval(
                    review_run if review_ok else None,
                    head_sha=head_after,
                    review_app_id=review_app_id,
                    verify_repo=verify_repo,
                )
                result["immune_panel"] = {
                    "verdict": panel_reason, "context": "after rebase gates",
                }
                if not panel_ok:
                    result["reason"] = (
                        "после rebase immune-панель Harness² не подтвердила "
                        f"approve на exact head {head_after[:12]} "
                        f"({panel_reason}) — {IMMUNE_RETRYABLE_MARKER}"
                    )
                    comment_on_pr(
                        gh, repo, pr_number,
                        _comment_body(
                            result["reason"], repo=repo, pr_number=pr_number
                        ),
                    )
                    return result
            # Give-up непосредственно перед повторным merge (TOCTOU после
            # rebase-гейтов и ожидания свежего review).
            result["give_up_refs"] = assert_not_given_up(
                gh, repo, pr_number,
                issue_number=issue_number, issue_repo=issue_repo,
            )
            # Свежий kill switch непосредственно перед повторным merge
            # (audit #639 п.4): пауза, включённая во время wait_for_gates,
            # обязана остановить второй merge_pr.
            paused, pause_source = kernel_pause_state(
                gh, repo, pause_value=pause_value, paused_value=paused_value
            )
            result["pause_source"] = pause_source
            if paused:
                result["paused"] = True
                result["reason"] = (
                    f"kill switch включился перед повторным merge после rebase: "
                    f"{pause_source}"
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


# ------------------------------------------- post-merge selftest / auto-revert
# Kernel merge делает код live сразу, а полный `core / selftest` идёт раз в
# сутки: сломанный main живёт тихо. После успешного merge запускаем быстрый
# детерминированный selftest на merge-коммите и:
#   success   → оставляем merge;
#   failure / timed_out → pause + revert merge-коммита (revert-ветка → PR → admin merge);
#   timeout / cancelled / skipped / прочий inconclusive conclusion / selftest
#               недоступен / revert не удался → fail-closed: pause, явная
#               ошибка, ненулевой exit (никакого тихого продолжения, без revert).
SELFTEST_WORKFLOW = "selftest.yml"
SELFTEST_WORKFLOW_REF = "main"
DEFAULT_SELFTEST_REPO = DEFAULT_REPO
DEFAULT_SELFTEST_WAIT_SECONDS = 600.0
DEFAULT_SELFTEST_POLL_SECONDS = 10.0
SELFTEST_RUN_LOOKUP_SECONDS = 120.0
FULL_SELFTEST_FALLBACK_WAIT_SECONDS = 1200.0
REVERT_BRANCH_PREFIX = "harness/revert-"
EXIT_POST_MERGE_FAILED = 4


def _short_git(proc: Any, limit: int = 500) -> str:
    text = f"{getattr(proc, 'stdout', '') or ''}\n{getattr(proc, 'stderr', '') or ''}"
    return text.strip()[-limit:]


def list_selftest_runs(
    gh: Any, repo: str, *, event: str = "workflow_dispatch", per_page: int = 30
) -> list[dict[str, Any]]:
    """Последние запуски workflow ``selftest.yml`` (новейшие первыми у GitHub)."""
    workflow = urllib.parse.quote(SELFTEST_WORKFLOW, safe="")
    data = gh.get(
        f"/repos/{repo}/actions/workflows/{workflow}/runs"
        f"?event={urllib.parse.quote(event, safe='')}&per_page={int(per_page)}"
    ) or {}
    if not isinstance(data, dict):
        raise KernelMergeError("GitHub вернул неожиданный payload runs selftest")
    runs = data.get("workflow_runs") or []
    if not isinstance(runs, list):
        raise KernelMergeError("GitHub вернул неожиданный payload runs selftest")
    return [run for run in runs if isinstance(run, dict)]


def dispatch_selftest(gh: Any, repo: str, *, ref: str) -> tuple[int, str]:
    """Запустить post-merge selftest; вернуть (baseline run id, режим).

    Baseline снимается ДО dispatch, чтобы потом выбрать именно свой запуск
    (id больше baseline), а не чужой ручной. Fast-режим — это ``mode=fast``
    и явный ``ref`` проверяемого SHA. Если workflow ещё не умеет входы
    (GitHub 422), запускаем полный selftest без inputs: это медленнее, но
    не тихий пропуск проверки. Любая другая ошибка dispatch'а фатальна.
    """
    runs = list_selftest_runs(gh, repo)
    baseline = max((int(run.get("id") or 0) for run in runs), default=0)
    path = f"/repos/{repo}/actions/workflows/{SELFTEST_WORKFLOW}/dispatches"
    try:
        gh.post(
            path,
            {"ref": SELFTEST_WORKFLOW_REF, "inputs": {"mode": "fast", "ref": ref}},
        )
        return baseline, "fast"
    except GitHubError as exc:
        if exc.status != 422:
            raise KernelMergeError(
                f"dispatch {SELFTEST_WORKFLOW} в {repo} не удался "
                f"(GitHub {exc.status}): {str(exc.body)[:200]}"
            ) from exc
    try:
        gh.post(path, {"ref": SELFTEST_WORKFLOW_REF})
    except GitHubError as exc:
        raise KernelMergeError(
            f"dispatch {SELFTEST_WORKFLOW} в {repo} не удался "
            f"(GitHub {exc.status}): {str(exc.body)[:200]}"
        ) from exc
    return baseline, "full-fallback"


def wait_for_selftest_run(
    gh: Any, repo: str, *, after_id: int, timeout: float, poll: float
) -> dict[str, Any]:
    """Дождаться запуска selftest с id > after_id (fail-closed по таймауту)."""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        runs = [
            run
            for run in list_selftest_runs(gh, repo)
            if int(run.get("id") or 0) > after_id
            and str(run.get("head_branch") or SELFTEST_WORKFLOW_REF)
            in (SELFTEST_WORKFLOW_REF, "")
        ]
        if runs:
            return min(runs, key=lambda run: int(run.get("id") or 0))
        if time.monotonic() >= deadline:
            raise KernelMergeError(
                f"не найден запуск {SELFTEST_WORKFLOW} в {repo} после dispatch "
                f"(id > {after_id}) за {int(timeout)}с"
            )
        time.sleep(max(0.2, poll))


def wait_for_selftest_conclusion(
    gh: Any, repo: str, run_id: int, *, timeout: float, poll: float
) -> tuple[str, dict[str, Any]]:
    """Ждать завершения запуска; таймаут возвращается как ``conclusion=timeout``."""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        run = gh.get(f"/repos/{repo}/actions/runs/{run_id}") or {}
        if not isinstance(run, dict):
            raise KernelMergeError(
                f"GitHub вернул неожиданный payload run {run_id}"
            )
        if str(run.get("status") or "") == "completed":
            return str(run.get("conclusion") or "unknown"), run
        if time.monotonic() >= deadline:
            return "timeout", run
        time.sleep(max(0.2, poll))


def set_repo_variable(gh: Any, repo: str, name: str, value: str) -> None:
    """Выставить repo variable (create при 404); ошибка = KernelMergeError."""
    body = {"name": name, "value": value}
    try:
        gh.patch(f"/repos/{repo}/actions/variables/{name}", body)
        return
    except GitHubError as exc:
        if exc.status != 404:
            raise KernelMergeError(
                f"не удалось выставить {name}={value!r} в {repo}: "
                f"GitHub {exc.status}"
            ) from exc
    try:
        gh.post(f"/repos/{repo}/actions/variables", body)
    except GitHubError as exc:
        raise KernelMergeError(
            f"не удалось создать {name}={value!r} в {repo}: GitHub {exc.status}"
        ) from exc


def _default_git_runner(
    cmd: list[str], *, cwd: Path, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd, cwd=str(cwd), env=env, capture_output=True, text=True, check=False
    )


def revert_merge_commit(
    gh: Any,
    repo: str,
    merge_sha: str,
    *,
    token: str,
    reason: str,
    git_runner: Any = None,
) -> dict[str, Any]:
    """Откатить merge-коммит: revert-ветка → PR → admin merge.

    Fail-closed: любой сбой (clone, конфликт revert, push, создание PR,
    merge revert-PR и запасной прямой push) — KernelMergeError. Токен в
    аргументы git не попадает: только через GIT_ASKPASS + env.
    """
    if not re.fullmatch(r"[0-9a-fA-F]{40}", str(merge_sha or "")):
        raise KernelMergeError(f"revert: некорректный merge SHA {merge_sha!r}")
    if not str(token or "").strip():
        raise KernelMergeError("revert: нет admin-токена для отката")
    git_runner = git_runner or _default_git_runner
    workdir = Path(tempfile.mkdtemp(prefix="kernel-revert-"))
    target = workdir / "fah-core"
    try:
        askpass = workdir / "askpass.sh"
        askpass.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            "  *sername*) printf %s x-access-token ;;\n"
            '  *) printf %s "$GIT_TOKEN" ;;\n'
            "esac\n",
            encoding="utf-8",
        )
        askpass.chmod(0o700)
        env = dict(os.environ)
        env.update(
            {
                "GIT_ASKPASS": str(askpass),
                "GIT_TOKEN": token,
                "GIT_TERMINAL_PROMPT": "0",
            }
        )

        clone = git_runner(
            ["git", "clone", "--quiet", f"https://github.com/{repo}.git", str(target)],
            cwd=workdir,
            env=env,
        )
        if clone.returncode != 0:
            raise KernelMergeError(
                f"revert: git clone {repo} не удался: {_short_git(clone)}"
            )
        checkout = git_runner(["git", "checkout", "--quiet", "main"], cwd=target, env=env)
        if checkout.returncode != 0:
            raise KernelMergeError(
                f"revert: git checkout main не удался: {_short_git(checkout)}"
            )
        revert = git_runner(
            ["git", "revert", "--no-edit", merge_sha], cwd=target, env=env
        )
        if revert.returncode != 0:
            # Squash-merge коммит имеет одного родителя, merge-коммит —
            # двух: сначала обычный revert, затем mainline -m 1.
            git_runner(["git", "revert", "--abort"], cwd=target, env=env)
            revert = git_runner(
                ["git", "revert", "-m", "1", "--no-edit", merge_sha],
                cwd=target,
                env=env,
            )
        if revert.returncode != 0:
            git_runner(["git", "revert", "--abort"], cwd=target, env=env)
            raise KernelMergeError(
                f"revert: git revert {merge_sha[:12]} не удался "
                f"(конфликт?): {_short_git(revert)}"
            )
        head = git_runner(["git", "rev-parse", "HEAD"], cwd=target, env=env)
        revert_sha = str(getattr(head, "stdout", "") or "").strip()
        if head.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", revert_sha):
            raise KernelMergeError(
                "revert: не удалось получить SHA revert-коммита"
            )
        branch = f"{REVERT_BRANCH_PREFIX}{merge_sha[:12]}-{int(time.time())}"
        push = git_runner(
            ["git", "push", "origin", f"HEAD:refs/heads/{branch}"],
            cwd=target,
            env=env,
        )
        if push.returncode != 0:
            raise KernelMergeError(
                f"revert: git push ветки {branch} не удался: {_short_git(push)}"
            )
        try:
            pr = gh.post(
                f"/repos/{repo}/pulls",
                {
                    "title": f"Revert kernel merge {merge_sha[:12]}",
                    "head": branch,
                    "base": "main",
                    "body": (
                        "Автоматический revert kernel merge.\n\n"
                        f"Причина: {reason}\n\n"
                        f"Исходный merge: {merge_sha}"
                    ),
                },
            ) or {}
        except Exception as exc:  # noqa: BLE001 — fail-closed
            raise KernelMergeError(
                f"revert: не удалось создать revert-PR: {exc}"
            ) from exc
        pr_number = int(pr.get("number") or 0) if isinstance(pr, dict) else 0
        if pr_number <= 0:
            raise KernelMergeError("revert: GitHub не вернул номер revert-PR")
        data = merge_pr(
            gh,
            repo,
            pr_number,
            head_sha=revert_sha,
            method="squash",
            title=f"Revert kernel merge {merge_sha[:12]}",
            message=reason,
        )
        cleanup_warnings: list[str] = []
        if not data.get("merged"):
            # Последний шанс: прямой push revert-коммита в main (admin
            # bypass). Если и это не вышло — состояние main не исправлено.
            direct = git_runner(
                ["git", "push", "origin", f"{revert_sha}:refs/heads/main"],
                cwd=target,
                env=env,
            )
            if direct.returncode != 0:
                raise KernelMergeError(
                    f"revert: revert-PR #{pr_number} не смержен "
                    f"({data.get('message') or 'нет ответа'}) и прямой push "
                    f"не удался: {_short_git(direct)}"
                )
            data = {"merged": True, "sha": revert_sha, "direct_push": True}
            # Revert-PR не мержился: закрыть его и удалить ветку, иначе
            # ручной merge открытого PR откатит revert (двойной revert).
            try:
                gh.patch(f"/repos/{repo}/pulls/{pr_number}", {"state": "closed"})
            except Exception as exc:  # noqa: BLE001 — main уже исправлен
                cleanup_warnings.append(
                    f"revert-PR #{pr_number} не закрыт: {exc}"
                )
            try:
                gh.delete_branch(repo, branch)
            except Exception as exc:  # noqa: BLE001
                cleanup_warnings.append(f"ветка {branch} не удалена: {exc}")
            if cleanup_warnings:
                data["cleanup_warnings"] = cleanup_warnings
        return {
            "reverted": True,
            "revert_sha": str(data.get("sha") or revert_sha),
            "revert_pr": pr_number,
            "branch": branch,
            "merge": data,
            "cleanup_warnings": cleanup_warnings,
        }
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _post_merge_comment(result: dict[str, Any], *, merge_sha: str) -> str:
    lines = [
        "## manage / kernel-merge: post-merge selftest",
        "",
        f"- Merge SHA: `{merge_sha or '?'}`",
    ]
    if result.get("ok"):
        lines.append("- Selftest: success — main остаётся как есть.")
    elif result.get("reverted"):
        revert = result.get("revert") or {}
        merge = revert.get("merge") or {}
        if merge.get("direct_push"):
            revert_line = (
                f"- Revert: прямой push в main (revert-PR "
                f"#{revert.get('revert_pr')} не смержен), "
                f"SHA `{revert.get('revert_sha')}`."
            )
        else:
            revert_line = (
                f"- Revert: PR #{revert.get('revert_pr')} смержен, "
                f"SHA `{revert.get('revert_sha')}`."
            )
        lines.extend(
            [
                "- Selftest: FAILED — main сломан после merge.",
                revert_line,
                "- `HARNESS_PAUSED=true`: дальнейшие merge ждут человека.",
            ]
        )
        for warning in revert.get("cleanup_warnings") or []:
            lines.append(f"- ПРЕДУПРЕЖДЕНИЕ revert: {warning}")
    else:
        lines.extend(
            [
                "- Selftest: FAIL-CLOSED.",
                f"- Причина: {result.get('reason') or '?'}",
                "- `HARNESS_PAUSED=true` (если удалось): нужен человек.",
            ]
        )
    if result.get("pause_error"):
        lines.append(f"- ОШИБКА pause: {result['pause_error']}")
    if result.get("revert_error"):
        lines.append(f"- ОШИБКА revert: {result['revert_error']}")
    lines.append("")
    return "\n".join(lines)


def _notify_post_merge(
    gh: Any,
    repo: str,
    *,
    pr_number: int,
    issue_number: int,
    issue_repo: str,
    body: str,
) -> list[str]:
    warnings: list[str] = []
    if pr_number > 0:
        try:
            comment_on_pr(gh, repo, pr_number, body)
        except Exception as exc:  # noqa: BLE001 — уведомление best-effort
            warnings.append(f"cannot comment PR #{pr_number}: {exc}")
    if issue_number > 0:
        try:
            gh.post(
                f"/repos/{issue_repo or repo}/issues/{issue_number}/comments",
                {"body": body},
            )
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"cannot comment issue #{issue_number}: {exc}")
    return warnings


def run_post_merge_selftest(
    gh: Any,
    repo: str,
    merge_sha: str,
    *,
    pr_number: int = 0,
    issue_number: int = 0,
    issue_repo: str = "",
    selftest_repo: str = "",
    admin_token: str = "",
    wait_seconds: float = DEFAULT_SELFTEST_WAIT_SECONDS,
    poll_seconds: float = DEFAULT_SELFTEST_POLL_SECONDS,
    lookup_seconds: float = SELFTEST_RUN_LOOKUP_SECONDS,
) -> dict[str, Any]:
    """Selftest на merge-коммите + revert/fail-closed по результату.

    Возвращает отчёт; ``fail_closed=True`` означает, что main не доказан
    исправленным и нужен человек (pause выставлен, если удалось).
    """
    selftest_repo = selftest_repo or DEFAULT_SELFTEST_REPO
    result: dict[str, Any] = {
        "attempted": True,
        "ok": False,
        "reverted": False,
        "fail_closed": False,
        "paused": False,
        "repo": selftest_repo,
        "merge_sha": merge_sha,
    }

    def pause() -> None:
        try:
            # Пауза kernel-merge читается из repo (kill switch того репо, чьи
            # PR мержим), а не из selftest_repo, где только гоняется selftest.
            set_repo_variable(gh, repo, HARD_PAUSE_VARIABLE, "true")
            result["paused"] = True
        except Exception as exc:  # noqa: BLE001 — не отменяет revert
            result["pause_error"] = str(exc)

    def finish_fail_closed(reason: str) -> dict[str, Any]:
        result["fail_closed"] = True
        result["reason"] = reason
        pause()
        result["notify_warnings"] = _notify_post_merge(
            gh,
            repo,
            pr_number=pr_number,
            issue_number=issue_number,
            issue_repo=issue_repo,
            body=_post_merge_comment(result, merge_sha=merge_sha),
        )
        return result

    if not merge_sha:
        return finish_fail_closed("post-merge selftest: нет merge SHA")

    try:
        baseline, mode = dispatch_selftest(gh, selftest_repo, ref=merge_sha)
    except Exception as exc:  # noqa: BLE001
        return finish_fail_closed(f"post-merge selftest не запущен: {exc}")
    result["mode"] = mode
    effective_wait = (
        wait_seconds
        if mode == "fast"
        else max(wait_seconds, FULL_SELFTEST_FALLBACK_WAIT_SECONDS)
    )
    try:
        run = wait_for_selftest_run(
            gh,
            selftest_repo,
            after_id=baseline,
            timeout=min(lookup_seconds, effective_wait),
            poll=poll_seconds,
        )
        run_id = int(run.get("id") or 0)
        result["run_id"] = run_id
        result["run_url"] = str(run.get("html_url") or "")
        conclusion, _final = wait_for_selftest_conclusion(
            gh, selftest_repo, run_id, timeout=effective_wait, poll=poll_seconds
        )
        result["conclusion"] = conclusion
    except Exception as exc:  # noqa: BLE001
        return finish_fail_closed(f"post-merge selftest: {exc}")

    if conclusion == "success":
        result["ok"] = True
        return result
    if conclusion == "timeout":
        return finish_fail_closed(
            f"post-merge selftest timeout ({int(effective_wait)}с): main не "
            "доказан, revert не делаю"
        )
    if conclusion not in {"failure", "timed_out"}:
        # cancelled/skipped/stale/neutral/action_required/startup_failure/
        # unknown: поломка main не доказана → fail-closed без revert.
        return finish_fail_closed(
            f"post-merge selftest: conclusion={conclusion} не доказывает "
            "поломку main, revert не делаю"
        )

    # Настоящий провал selftest (failure/timed_out): main сломан → pause + revert.
    result["reason"] = f"post-merge selftest провален: conclusion={conclusion}"
    pause()
    try:
        result["revert"] = revert_merge_commit(
            gh,
            repo,
            merge_sha,
            token=admin_token,
            reason=str(result["reason"]),
        )
        result["reverted"] = True
    except Exception as exc:  # noqa: BLE001
        result["revert_error"] = str(exc)
        result["fail_closed"] = True
    result["notify_warnings"] = _notify_post_merge(
        gh,
        repo,
        pr_number=pr_number,
        issue_number=issue_number,
        issue_repo=issue_repo,
        body=_post_merge_comment(result, merge_sha=merge_sha),
    )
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
    parser.add_argument("--repo", default=DEFAULT_REPO, help="owner/repo (только fah-core)")
    parser.add_argument("--pr", required=True, type=int, help="номер PR")
    parser.add_argument("--head-sha", default="", help="ожидаемый head SHA (из dispatch)")
    parser.add_argument(
        "--issue",
        type=int,
        default=0,
        help="номер queue-issue для финализации после merge (0 = не финализировать)",
    )
    parser.add_argument(
        "--issue-repo",
        default="",
        help="owner/repo queue-issue (пусто = репозиторий PR); нужна для "
             "проверки terminal-лейбла harness:give-up на связанной issue",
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
    parser.add_argument("--wait-seconds", type=float, default=2400.0,
                        help="сколько ждать зелёных гейтов (default 2400)")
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
    parser.add_argument("--selftest-repo", default=DEFAULT_SELFTEST_REPO,
                        help="репозиторий, где живёт core / selftest "
                             f"(default {DEFAULT_SELFTEST_REPO})")
    parser.add_argument("--selftest-wait-seconds", type=float,
                        default=DEFAULT_SELFTEST_WAIT_SECONDS,
                        help="сколько ждать post-merge selftest "
                             f"(default {int(DEFAULT_SELFTEST_WAIT_SECONDS)})")
    parser.add_argument("--selftest-poll-interval", type=float,
                        default=DEFAULT_SELFTEST_POLL_SECONDS,
                        help="интервал опроса запуска selftest")
    parser.add_argument("--no-post-merge-selftest", dest="post_merge_selftest",
                        action="store_false",
                        help="явно отключить post-merge selftest (по умолчанию включён)")
    parser.set_defaults(post_merge_selftest=True)
    parser.add_argument("--out", default="", help="куда писать JSON-результат")
    args = parser.parse_args(argv)

    if args.repo not in ALLOWED_REPOS:
        parser.error(
            f"repo {args.repo!r} не входит в allow-list ({', '.join(sorted(ALLOWED_REPOS))})"
        )
    if args.issue_repo and not VERIFY_REPO_RE.fullmatch(args.issue_repo.strip()):
        parser.error(
            f"issue-repo {args.issue_repo!r} некорректен (ожидается owner/repo)"
        )
    if not VERIFY_REPO_RE.fullmatch(str(args.selftest_repo or "").strip()):
        parser.error(
            f"selftest-repo {args.selftest_repo!r} некорректен (ожидается owner/repo)"
        )

    try:
        review_app_id = _parse_app_id(args.review_app_id, flag="--review-app-id")
        manage_app_id = _parse_app_id(args.manage_app_id, flag="--manage-app-id")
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
            wait_seconds=args.wait_seconds,
            poll_interval=args.poll_interval,
            issue_number=args.issue,
            issue_repo=args.issue_repo.strip(),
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

    # Post-merge selftest: только после реально состоявшегося merge.
    # already_merged не проверяем повторно (merge SHA неизвестен/устарел).
    if (
        result.get("merged")
        and not result.get("already_merged")
        and args.post_merge_selftest
    ):
        post = run_post_merge_selftest(
            gh,
            args.repo,
            str(result.get("sha") or ""),
            pr_number=args.pr,
            issue_number=args.issue,
            issue_repo=args.issue_repo.strip(),
            selftest_repo=args.selftest_repo.strip(),
            admin_token=token,
            wait_seconds=args.selftest_wait_seconds,
            poll_seconds=args.selftest_poll_interval,
        )
        result["post_merge_selftest"] = post

    if args.out:
        Path(args.out).write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(json.dumps(result, ensure_ascii=False))
    post = result.get("post_merge_selftest") or {}
    if post and not post.get("ok"):
        # Selftest провален/не доказан: workflow обязан быть красным, даже
        # если revert удался. Тихого зелёного быть не может.
        return EXIT_POST_MERGE_FAILED
    if result.get("merged"):
        return 0
    # kill switch — намеренная остановка, а не сбой: отдельный exit code.
    return 3 if result.get("paused") else 1


if __name__ == "__main__":
    raise SystemExit(main())
