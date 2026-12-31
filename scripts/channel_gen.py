#!/usr/bin/env python3
"""Аудит, проверка и генерация manual-dev каналов (PR3).

Команды PR1 (read-only, без изменений контракта):

``scan``
    Открытые PR инфраструктурных репо → кандидаты в каналы: точные
    ``allowed_paths`` из Files API, native checks на head SHA и ровно один
    вердикт (candidate/existing/stacked/draft/missing-native/...).

``check``
    Манифест ``manual-dev-channels.yml`` (+ guard-тест) против live GitHub:
    дубли, enabled-on-merged/closed, head/base drift, exact Files API,
    native checks, backlog-маркеры, mergeable state.  ``--offline`` оставляет
    только статический анализ (схема, дубли, guard-множества).

Команды PR2 (генерация; по умолчанию dry-run — unified diff, ``--write``
применяет изменения):

``add``
    ``add --repo R --pr N [--pr M]...``: live re-GET PR (head, mergeable,
    Files API, check-runs), точный отсортированный file-set → YAML-блок
    §5.2 в конец манифеста + оба guard-множества (§5.4) + точечный
    ``assertFalse`` → ``assertTrue``.  Идемпотентность: идентичный блок —
    no-op; другой head/пути — отказ с diff.  Батч all-or-nothing.
    Superseded-путь (``superseded_id``, напр. ``<slug>-<pr>b``): если у PR
    уже есть enabled-канал с ДРУГИМ ``allowed_paths`` (дрейф file-set PR) и
    PR merge-ready, добавляется НОВЫЙ канал с этим id и точными live-путями;
    старая запись остаётся (I6).  Пара с попарно различными наборами путей
    для merger'а не двусмысленна (exact-match ``check_path_policy``) и даёт
    advisory W-DUP, а не E-DUP (``_duplicate_finding``).

``self``
    ``self --pr N [--branch B]``: self-канал policy-PR
    ``fah-manage-settings-<N>`` с allowed_paths ровно из двух policy-файлов
    и head_ref = ветка PR.  В выводе — напоминание про dispatch с
    workflow-ref = ветка PR (для PR merger-кода — ``ref=main``).  Генератор
    никогда не диспатчит.

Команда PR3 (lifecycle; по умолчанию dry-run, ``--write`` применяет):

``cleanup``
    Enabled-каналы на merged/closed PR → ``enabled: false`` + audit-комментарий
    (PR-состояние, merge SHA/дата, причина) и правка guard enabled-set.
    Backlog-маркер ``# enabled-on-merged: <причина>; owner <x>; since <date>``
    (§5.3) или ``--allow-backlog`` оставляют канал enabled и видны как
    W-BACKLOG. PR не найден → E-STALE-REPO. Disabled audit-записи не удаляются
    и не переписываются (I6).

GitHub-доступ только GET через ``scripts/gh.py::GitHub.get`` (проверяется
тестом); никаких dispatch/записей в GitHub, токен не логируется.  После
любой записи: ``load_policy`` + повторный парс guard + счётчики блоков/
комментариев; любая ошибка → авто-revert из бэкапа и отказ (fail-closed).
"""
from __future__ import annotations

import argparse
import ast
import bisect
import datetime
import difflib
import errno
import json
import os
import re
import stat
import subprocess
import sys
import urllib.parse
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Sequence

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from fah_config import canonical_owner, canonical_repo, normalize_repo, same_repo  # noqa: E402
from gh import GitHub, GitHubError  # noqa: E402
from manual_dev_merge import (  # noqa: E402
    CHANNEL_ID_RE as MDM_CHANNEL_ID_RE,
    ChannelPolicy,
    ManualDevMergeError,
    load_policy,
)

OWNER = canonical_owner()
CORE_REPO = canonical_repo("core")
SELF_REPO = canonical_repo("manage")
DEFAULT_MANIFEST = ROOT / "manual-dev-channels.yml"
DEFAULT_GUARD_TEST = ROOT / "tests" / "test_manual_dev_merge.py"

# Self-канал policy-PR меняет ровно два файла (§3.5, I5).
POLICY_PR_PATHS = ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py")
# Полная длина строки комментария аудита ≤ 100 символов (§5.2).
AUDIT_LINE_LIMIT = 100

ID_GUARD_TEST = "test_required_channels_and_frozen_policy_are_exact"
ENABLED_GUARD_TEST = "test_enabled_channels_are_exactly_the_current_open_wave"

MAX_PAGES = 50
PER_PAGE = 100

# Файлы канала (манифест и guard-тест) читаются из checkout: реальный
# манифест — сотни КБ, guard-тест — сотни КБ, 4 МиБ с большим запасом.
# Лимит выровнен с fah-core scripts.common.MAX_JSON_BYTES и
# chronicle.MAX_TREE_FILE_BYTES (4 МиБ); больше — fail-closed до чтения
# целиком (как _read_capped в fah-core).
MAX_CHANNEL_FILE_BYTES = 4 * 1024 * 1024
# Вывод ``gh pr list --json ... --limit 1000`` включает тела PR (GitHub
# ограничивает тело PR 65536 символами): 1000 * 64 KiB = 64 МиБ с запасом.
MAX_GH_JSON_BYTES = 64 * 1024 * 1024
# Machine-маркер ``channel-cleanup`` в теле PR: тело PR <= 64 KiB (лимит
# GitHub), маркер с id каналов заведомо меньше.
MAX_CLEANUP_MARKER_BYTES = 64 * 1024

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _read_bounded_bytes(
    path: Path,
    *,
    max_bytes: int = MAX_CHANNEL_FILE_BYTES,
    follow_symlinks: bool = False,
) -> bytes:
    """Прочитать обычный файл с лимитом байт; по умолчанию без симлинков.

    lstat + O_NOFOLLOW + fstat(S_ISREG): симлинк (в т.ч. подменённый между
    проверкой пути и open) или не обычный файл отвергаются до чтения.
    Размер проверяется по fstat до чтения и повторно по факту (гонка роста
    после stat). Ошибка — OSError(errno), как у read_bytes, чтобы вызывающие
    сохраняли свои существующие error-пути. ``follow_symlinks=True`` — только
    для строго оператор-локальных доверенных входов (например, --plan).
    """
    flags = os.O_RDONLY
    if not follow_symlinks:
        lst = os.lstat(path)
        if stat.S_ISLNK(lst.st_mode):
            raise OSError(
                errno.ELOOP, f"symlink rejected (fail-closed): {path}"
            )
        flags |= _NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if not follow_symlinks and exc.errno == errno.ELOOP:
            # ELOOP — подмена на симлинк между lstat и open.
            raise OSError(
                errno.ELOOP, f"symlink rejected (fail-closed): {path}"
            ) from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(
                errno.EINVAL, f"not a regular file (fail-closed): {path}"
            )
        if st.st_size > max_bytes:
            raise OSError(
                errno.EFBIG,
                f"file too large ({st.st_size} bytes > {max_bytes}; "
                f"fail-closed): {path}",
            )
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(max_bytes + 1)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(raw) > max_bytes:
        raise OSError(
            errno.EFBIG,
            f"file too large (> {max_bytes} bytes; fail-closed): {path}",
        )
    return raw


def _read_bounded_text(
    path: Path,
    *,
    max_bytes: int = MAX_CHANNEL_FILE_BYTES,
    follow_symlinks: bool = False,
) -> str:
    """UTF-8-текст через ``_read_bounded_bytes`` (те же лимит и no-follow)."""
    return _read_bounded_bytes(
        path, max_bytes=max_bytes, follow_symlinks=follow_symlinks
    ).decode("utf-8")

# Native checks по repo-конвенции (§4.1 спеки).  Неизвестный repo без
# --native-check = fail-closed ошибка, а не догадка.
NATIVE_CHECKS: dict[str, tuple[str, ...]] = {
    canonical_repo("core"): ("test",),
    canonical_repo("manage"): ("test",),
    canonical_repo("work"): ("test",),
    canonical_repo("console"): ("test",),
    canonical_repo("connection"): ("test",),
    canonical_repo("shell"): ("unit", "parity"),
    canonical_repo("docs"): ("docs",),
    canonical_repo("verify"): ("test", "verify"),
    f"{OWNER}/dev-oauth": ("test",),
}
DEFAULT_REPOS: tuple[str, ...] = tuple(NATIVE_CHECKS)

BLOCK_ID_RE = re.compile(r"^  ([^:#\s][^:#]*):\s*$")
ENABLED_LINE_RE = re.compile(r"^    enabled:\s*(true|false)\s*$")
BACKLOG_MARKER_RE = re.compile(r"#\s*enabled-on-merged:\s*(.*)$")
# §5.3: маркер обязан нести причину, owner'а и дату. Свободный текст без них
# не считается маркером и не оправдывает enabled-на-merged молча.
BACKLOG_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
BACKLOG_OWNER_RE = re.compile(r"\bowner\s+([^;.]+)")
VERIFIED_HEAD_RE = re.compile(r"Verified head\s+([0-9a-f]{7,40})")
# Self-аудит не утверждает head/native/mergeable: снимок генерится ДО коммита
# и всегда описывает предыдущий head, а live exact head перепроверяет merger.
SELF_AUDIT_RE = re.compile(r"Self-channel for #\d+\b")
# Аудит-комментарий — непрерывный run ``#``-строк от строки с ``Verified
# head`` (старые записи) или ``Self-channel for #N`` (новые self-записи) до
# ``enabled:``; на этих якорях run заканчивается (чужие комментарии после
# аудита не затираются).
AUDIT_RUN_STOP_RE = re.compile(r"#\s*(Disabled:|enabled-on-merged:)")
# Сегменты аудит-комментария (§5.2) начинаются с этих префиксов; иначе
# строка считается продолжением только при жёстком переносе (ровно budget).
AUDIT_SEGMENT_PREFIXES = (
    "Verified head ",
    "native ",
    "mergeable_state=",
    "added ",
    # Неавторитетный self-аудит (новые записи): его строки-продолжения.
    "Self-channel for ",
    "generated_at ",
    "head/native/mergeable ",
    "snapshot ",
)
LEGACY_REPO_PREFIX = "harness-"

BLOCKED_MERGEABLE_STATES = frozenset({"dirty", "unknown"})


class ChannelGenError(RuntimeError):
    """Операционная ошибка: неверный ввод, нет токена, неизвестная конвенция."""


# ------------------------------------------------------------------- dataclasses
@dataclass(frozen=True)
class LivePR:
    """Снимок PR из live API (только данные, без поведения)."""

    repo: str
    number: int
    head_ref: str
    head_sha: str
    base_ref: str
    draft: bool
    mergeable: bool | None
    mergeable_state: str
    title: str
    body: str
    state: str
    merged_at: str | None


@dataclass(frozen=True)
class Candidate:
    """PR-кандидат в канал с точными live-данными и одним вердиктом."""

    channel_id: str
    repo: str
    pr: int
    head_ref: str
    head_sha: str
    base_ref: str
    allowed_paths: tuple[str, ...]
    native_checks: tuple[str, ...]
    native: dict[str, str]
    mergeable: bool | None
    mergeable_state: str
    state: str
    verdict: str
    warnings: tuple[str, ...] = ()
    detail: str = ""
    # Вердикт по merge-гейтам (open/non-draft/base main/mergeable/native/
    # context) независимо от ``existing``: для PR с дрейфовавшим каналом
    # merge-train решает, можно ли предложить superseded-канал с суффиксом.
    gate_verdict: str = ""
    # Имена labels PR (для гейтов вроде unconfirmed-лейбла); as_json прежний.
    labels: tuple[str, ...] = ()

    def as_json(self) -> dict[str, Any]:
        return {
            "channel_id": self.channel_id,
            "repo": self.repo,
            "pr": self.pr,
            "head_ref": self.head_ref,
            "head_sha": self.head_sha,
            "base_ref": self.base_ref,
            "allowed_paths": list(self.allowed_paths),
            "native_checks": list(self.native_checks),
            "native": dict(self.native),
            "mergeable": self.mergeable,
            "mergeable_state": self.mergeable_state,
            "state": self.state,
            "verdict": self.verdict,
            "warnings": list(self.warnings),
            "detail": self.detail,
            "gate_verdict": self.gate_verdict,
        }


@dataclass(frozen=True)
class Finding:
    """Одна находка check: код, канал и человекочитаемая деталь."""

    code: str
    channel: str
    detail: str
    severity: str = ""
    # Advisory-W не повышается --strict'ом: исторические superseded-дубли
    # (W-DUP) не удаляются (I6) и не расширяют права dispatch, поэтому
    # strict-CI не должен быть вечно красным из-за audit-истории.
    advisory: bool = False

    @property
    def base_severity(self) -> str:
        if self.severity:
            return self.severity
        return "error" if self.code.startswith("E-") else "warn"

    def effective_severity(self, strict: bool) -> str:
        if self.base_severity == "error":
            return "error"
        if self.advisory:
            return "warn"
        return "error" if strict else "warn"

    def as_json(self) -> dict[str, str]:
        return {"code": self.code, "channel": self.channel, "detail": self.detail}


@dataclass
class CheckResult:
    findings: list[Finding]
    strict: bool = False

    def counts(self) -> dict[str, int]:
        counts = {"error": 0, "warn": 0}
        for finding in self.findings:
            counts[finding.effective_severity(self.strict)] += 1
        return counts

    def ok(self) -> bool:
        return self.counts()["error"] == 0

    def exit_code(self) -> int:
        return 0 if self.ok() else 1

    def as_json(self) -> dict[str, Any]:
        return {
            "ok": self.ok(),
            "counts": self.counts(),
            "findings": [finding.as_json() for finding in self.findings],
        }


# ------------------------------------------------------------- add/self results
@dataclass(frozen=True)
class MutateAction:
    """Одно действие add/self над каналом (или отказ с причиной)."""

    action: str  # append | update-comment | noop | refused
    channel: str
    repo: str
    pr: int
    detail: str = ""


@dataclass
class MutateOutcome:
    """Итог мутирующей команды: действия, diffs и (для self) напоминание.

    ``manifest_text``/``guard_text`` -- готовые тексты после правок (пустые,
    если запись отклонена или ничего не менялось).  Их использует merge-train
    для read-only драфта policy-записи: CLI печатает только diffs, контракт
    вывода не меняется.
    """

    actions: list[MutateAction]
    changed: bool
    refused: bool
    manifest_diff: str = ""
    guard_diff: str = ""
    notes: list[str] = None  # type: ignore[assignment]
    reminder: str | None = None
    manifest_text: str = ""
    guard_text: str = ""

    def __post_init__(self) -> None:
        if self.notes is None:
            self.notes = []


@dataclass
class CleanupOutcome:
    """Итог cleanup: действия по каналам, находки и (dry-run) diffs."""

    actions: list[MutateAction]
    findings: list[Finding]
    changed: bool
    written: bool = False
    manifest_diff: str = ""
    guard_diff: str = ""
    notes: list[str] = field(default_factory=list)


# ------------------------------------------------------------------------- API
class ApiCache:
    """Мемоизация GET на один запуск; мутирующих методов нет by design."""

    def __init__(self, gh: Any) -> None:
        self.gh = gh
        self._data: dict[str, Any] = {}

    def get(self, path: str) -> Any:
        if path not in self._data:
            self._data[path] = self.gh.get(path)
        return self._data[path]


def _paginate(api: ApiCache, template: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):
        data = api.get(template.format(page=page))
        if data is None:
            return out
        if not isinstance(data, list):
            raise ChannelGenError(f"GitHub вернул неожиданный payload списка: {template}")
        chunk = [item for item in data if isinstance(item, dict)]
        out.extend(chunk)
        if len(data) < PER_PAGE:
            return out
    raise ChannelGenError(f"слишком много страниц: {template}")


def list_open_pulls(api: ApiCache, repo: str) -> list[dict[str, Any]]:
    return _paginate(api, f"/repos/{repo}/pulls?state=open&per_page={PER_PAGE}&page={{page}}")


def get_pull(api: ApiCache, repo: str, number: int) -> dict[str, Any]:
    data = api.get(f"/repos/{repo}/pulls/{number}")
    if not isinstance(data, dict):
        raise ChannelGenError(f"GitHub вернул неожиданный payload PR {repo}#{number}")
    return data


def list_pull_files(api: ApiCache, repo: str, number: int) -> list[str]:
    entries = _paginate(
        api, f"/repos/{repo}/pulls/{number}/files?per_page={PER_PAGE}&page={{page}}"
    )
    names = {str(entry.get("filename")) for entry in entries if entry.get("filename")}
    return sorted(names)


def list_check_runs(api: ApiCache, repo: str, sha: str) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):
        query = urllib.parse.urlencode(
            {"per_page": str(PER_PAGE), "filter": "latest", "page": str(page)}
        )
        data = api.get(f"/repos/{repo}/commits/{sha}/check-runs?{query}")
        if not isinstance(data, dict):
            raise ChannelGenError("GitHub вернул неожиданный payload check runs")
        chunk = data.get("check_runs") or []
        if not isinstance(chunk, list):
            raise ChannelGenError("GitHub вернул неожиданный payload check runs")
        runs.extend(run for run in chunk if isinstance(run, dict))
        if len(chunk) < PER_PAGE:
            return runs
    raise ChannelGenError("слишком много страниц check runs")


def _run_id(run: dict[str, Any]) -> int:
    try:
        return int(run.get("id") or 0)
    except (TypeError, ValueError):
        return 0


def latest_checks(runs: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Последний run по каждому имени (защита от повторных записей)."""
    latest: dict[str, dict[str, Any]] = {}
    for run in runs:
        name = str(run.get("name") or "")
        if not name:
            continue
        previous = latest.get(name)
        if previous is None or _run_id(run) >= _run_id(previous):
            latest[name] = run
    return latest


def check_status(run: dict[str, Any] | None) -> str:
    if run is None:
        return "missing"
    status = str(run.get("status") or "")
    conclusion = str(run.get("conclusion") or "")
    if status == "completed" and conclusion == "success":
        return "success"
    if status != "completed":
        return status or "pending"
    return conclusion or "failure"


def _pull_number(pr: dict[str, Any]) -> int:
    number = pr.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        raise ChannelGenError(f"PR payload без корректного number: {pr.get('number')!r}")
    return number


# ------------------------------------------------------- backlog/cleanup text
def parse_backlog_marker(text: str | None) -> tuple[str, str, str] | None:
    """Разобрать backlog-маркер §5.3: ``(reason, owner, since)`` или ``None``.

    Формат строгий: непустая причина + ``owner <name>`` + дата ``YYYY-MM-DD``.
    Маркер без даты/owner'а не считается валидным: он не должен молча
    оправдывать enabled-на-merged навсегда.
    """
    if not text:
        return None
    date = BACKLOG_DATE_RE.search(text)
    owner = BACKLOG_OWNER_RE.search(text)
    if date is None or owner is None:
        return None
    cut = min(date.start(), owner.start())
    reason = text[:cut].strip(" \t;.,")
    owner_name = owner.group(1).strip()
    if not reason or not owner_name:
        return None
    return reason, owner_name, date.group(1)


def pr_audit_date(pr: dict[str, Any]) -> str:
    """Дата для audit-комментария cleanup: merged_at/closed_at, иначе сегодня."""
    for key in ("merged_at", "closed_at", "updated_at"):
        value = pr.get(key)
        if isinstance(value, str) and len(value) >= 10:
            return value[:10]
    return datetime.date.today().isoformat()


def disabled_comment(
    pr: int, *, merged_sha: str | None, date: str, closed: bool
) -> str:
    """Audit-комментарий cleanup (§3.4): состояние PR, дата и причина."""
    if closed:
        return (
            f"    # Disabled: PR #{pr} closed without merge on {date}; "
            "kept for audit."
        )
    return (
        f"    # Disabled: PR #{pr} merged as {merged_sha} on {date}; "
        "kept for audit record."
    )


# -------------------------------------------------------- guard/manifest editing
def balanced_groups(text: str, base: int = 0) -> list[tuple[int, int]]:
    """Сбалансированные ``{...}``-группы с учётом строк и комментариев.

    Возвращает абсолютные офсеты ``(open, close_exclusive)`` в порядке
    появления.  Скобки внутри строк (включая triple-quoted) и комментариев
    не участвуют в балансе: форматирование теста не должно ломать парсер
    (§5.4, риск 3).
    """
    groups: list[tuple[int, int]] = []
    depth = 0
    start: int | None = None
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "#":
            newline = text.find("\n", index)
            index = length if newline == -1 else newline + 1
            continue
        if char in "\"'":
            if text[index : index + 3] == char * 3:
                closing = text.find(char * 3, index + 3)
                index = length if closing == -1 else closing + 3
                continue
            cursor = index + 1
            while cursor < length:
                if text[cursor] == "\\":
                    cursor += 2
                    continue
                if text[cursor] == char or text[cursor] == "\n":
                    break
                cursor += 1
            index = cursor + 1
            continue
        if char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}" and depth > 0:
            depth -= 1
            if depth == 0 and start is not None:
                groups.append((base + start, base + index + 1))
                start = None
        index += 1
    return groups


def wrap_comment_segments(segments: Sequence[str]) -> list[str]:
    """Завернуть сегменты аудита в ``    # ...``-строки ≤ AUDIT_LINE_LIMIT.

    Сегменты соединяются ``; ``; переполнение продолжается следующей
    ``#``-строкой (§5.2), слишком длинный сегмент жёстко режется.
    """
    indent = "    # "
    budget = AUDIT_LINE_LIMIT - len(indent)
    lines: list[str] = []
    current = ""
    for raw in segments:
        segment = " ".join(str(raw).split())
        while len(segment) > budget:
            lines.append(segment[:budget])
            segment = segment[budget:]
        if not segment:
            continue
        if not current:
            current = segment
        elif len(current) + 2 + len(segment) <= budget:
            current = f"{current}; {segment}"
        else:
            lines.append(current)
            current = segment
    if current:
        lines.append(current)
    return [f"{indent}{line}" for line in lines]


def audit_comment_lines(
    *,
    head_sha: str,
    native_checks: Sequence[str],
    native: dict[str, str],
    mergeable_state: str,
    repo: str,
    pr: int,
) -> list[str]:
    """Комментарий аудита §5.2: дата, PR, exact head и напоминание про гейт."""
    pairs = ",".join(f"{name}={native.get(name, 'missing')}" for name in native_checks)
    today = datetime.date.today().isoformat()
    return wrap_comment_segments(
        [
            f"Verified head {head_sha}",
            f"native {pairs}",
            f"mergeable_state={mergeable_state}",
            f"added {today} for {repo}#{pr}",
            "Verified head is audit only: the trusted merger re-checks the "
            "live exact head before dispatch",
        ]
    )


def self_audit_comment_lines(*, pr: int, branch: str) -> list[str]:
    """Неавторитетный audit-комментарий self-канала (не утверждение о head).

    Self-запись генерится ДО коммита в ветку PR, поэтому любой снимок
    head/native/mergeable в ней по построению описывает предыдущий head
    (ложный stale-reject).  Merger и так перепроверяет live exact head, так
    что комментарий фиксирует только факт генерации и явно снимает с себя
    авторитетность; значения ``queued``/``blocked`` сюда не попадают.
    """
    today = datetime.date.today().isoformat()
    return wrap_comment_segments(
        [
            f"Self-channel for #{pr} {branch}",
            f"generated_at {today}",
            "head/native/mergeable are validated live by the trusted merger",
            "snapshot is not authoritative",
        ]
    )


def render_channel_block(
    *,
    channel_id: str,
    enabled: bool,
    repository: str,
    base_ref: str,
    head_ref: str,
    pr: int,
    native_checks: Sequence[str],
    allowed_paths: Sequence[str] | None,
    comment_lines: Sequence[str],
    issue: int | None = None,
    issue_repo: str | None = None,
) -> str:
    """Golden-блок §5.2: 2-space indent, фиксированный порядок полей."""
    # A-39: генератор пишет только канонические имена (алиасы нормализуются).
    repository = normalize_repo(repository)
    if issue_repo is not None:
        issue_repo = normalize_repo(issue_repo)
    lines = [f"  {channel_id}:"]
    lines.extend(comment_lines)
    lines.append(f"    enabled: {'true' if enabled else 'false'}")
    lines.append(f"    repository: {repository}")
    lines.append(f"    base_ref: {base_ref}")
    lines.append(f"    head_ref: {head_ref}")
    lines.append(f"    pr: {pr}")
    lines.append(f"    native_checks: [{', '.join(native_checks)}]")
    lines.append(f"    issue: {'null' if issue is None else issue}")
    lines.append(f"    issue_repo: {'null' if issue_repo is None else issue_repo}")
    if allowed_paths is None:
        lines.append("    allowed_paths: null")
    else:
        if not allowed_paths:
            raise ChannelGenError(
                "allowed_paths пуст: strict schema принимает только непустой "
                "список или null; пустой Files API = отказ (fail-closed)"
            )
        lines.append("    allowed_paths:")
        lines.extend(f"      - {path}" for path in allowed_paths)
    return "\n".join(lines)


def unified_diff_text(old: str, new: str, label: str) -> str:
    """Unified diff двух версий файла (для dry-run печати)."""
    diff = difflib.unified_diff(
        old.splitlines(),
        new.splitlines(),
        fromfile=f"a/{label}",
        tofile=f"b/{label}",
        lineterm="",
    )
    return "\n".join(diff)


def check_added_whitespace(before: str, after: str, label: str) -> None:
    """Локальный эквивалент ``git diff --check``: добавленные строки без
    trailing whitespace/CR (fail-closed после записи)."""
    added = Counter(after.splitlines()) - Counter(before.splitlines())
    for line in sorted(added):
        if line != line.rstrip() or "\r" in line:
            raise ChannelGenError(
                f"post-write validation: added line with trailing whitespace "
                f"in {label}: {line!r}"
            )


def comment_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.lstrip().startswith("#")]


def comment_line_count(text: str) -> int:
    return len(comment_lines(text))


def git_dirty_lines(paths: Sequence[Path]) -> list[str]:
    """Строки ``git status --porcelain`` для файлов.

    Проверка обязательна перед записью: вне git-репозитория или при сбое git
    состояние файлов неизвестно, поэтому это отказ (fail-closed), а не «чисто».
    """
    resolved = [Path(path).resolve() for path in paths]
    if not resolved:
        return []
    # Репозиторий определяется от каталога файлов, а не от cwd процесса:
    # иначе чужая cwd даёт «outside repository» даже для файлов внутри git.
    try:
        common = Path(os.path.commonpath([path.parent for path in resolved]))
    except ValueError as exc:  # разные диски и т.п.
        raise ChannelGenError(
            f"cannot verify worktree state (no common parent): {exc}"
        ) from exc
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain", "--", *[str(path) for path in resolved]],
            cwd=str(common),
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ChannelGenError(
            f"cannot verify worktree state (git failed): {exc}"
        ) from exc
    if proc.returncode != 0:
        reason = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise ChannelGenError(
            "cannot verify worktree state (git status failed): "
            + (reason[0] if reason else f"exit {proc.returncode}")
        )
    return [line for line in proc.stdout.splitlines() if line.strip()]


def candidate_drift(first: Candidate, second: Candidate) -> str:
    """Поле, изменившееся между двумя live-снимками (TOCTOU-защита)."""
    for field in (
        "head_ref",
        "head_sha",
        "base_ref",
        "state",
        "mergeable",
        "mergeable_state",
        "allowed_paths",
        "native",
    ):
        if getattr(first, field) != getattr(second, field):
            return field
    return ""


# ---------------------------------------------------------------- channel ids
def channel_slug(repo: str) -> str:
    """``fah-core`` → ``core``; остальные репо — собственное имя."""
    if same_repo(repo, CORE_REPO):
        return "core"
    return repo.split("/", 1)[-1]


def channel_id_for(
    repo: str,
    pr: int,
    *,
    existing: dict[str, tuple[str, int]] | None = None,
    override: str | None = None,
) -> str:
    """``<slug>-<pr>``; коллизия с чужим id требует явного override."""
    if override:
        if not _valid_channel_id(override):
            raise ChannelGenError(f"небезопасный channel id {override!r}")
        return override
    channel_id = f"{channel_slug(repo)}-{pr}"
    occupied = (existing or {}).get(channel_id)
    if occupied is not None and occupied != (repo, pr):
        owner_repo, owner_pr = occupied
        raise ChannelGenError(
            f"channel id {channel_id!r} уже занят {owner_repo}#{owner_pr}; "
            "передайте --channel-id"
        )
    return channel_id


def _valid_channel_id(channel_id: str) -> bool:
    return bool(MDM_CHANNEL_ID_RE.fullmatch(channel_id))


# Суффиксы superseded-каналов (<slug>-<pr><suffix>): 'b' после базового id,
# далее по алфавиту; 'a' не используется, чтобы не путать с базовым каналом.
SUPERSEDED_SUFFIXES = "bcdefghijklmnopqrstuvwxyz"


def is_superseded_channel_id(repo: str, pr: int, channel_id: str) -> bool:
    """``channel_id`` — суффикс-id второго канала этого же PR (``base+буквы``)."""
    base = f"{channel_slug(repo)}-{pr}"
    if not channel_id.startswith(base):
        return False
    tail = channel_id[len(base) :]
    return bool(tail) and all(ch in SUPERSEDED_SUFFIXES for ch in tail)


def next_superseded_channel_id(
    repo: str, pr: int, taken: Sequence[str] | set[str]
) -> str:
    """Свободный детерминированный id вида ``<slug>-<pr>b`` для того же PR.

    Прецедент ``fah-core-366b``: дрейфовавший enabled-канал остаётся в
    манифесте как audit-запись (I6), а второй канал получает буквенный
    суффикс.  ``taken`` -- все занятые id (манифест + live main/открытые
    policy-PR), чтобы не столкнуться с чужим id.
    """
    base = f"{channel_slug(repo)}-{pr}"
    occupied = set(taken or ())
    for suffix in SUPERSEDED_SUFFIXES:
        candidate = f"{base}{suffix}"
        if not _valid_channel_id(candidate):
            break
        if candidate in occupied:
            continue
        return candidate
    raise ChannelGenError(
        f"нет свободного superseded channel id для {repo}#{pr} "
        f"(база {base!r}, суффиксы {SUPERSEDED_SUFFIXES!r} заняты/невалидны)"
    )


def _raw_path_set(raw: dict[str, Any]) -> frozenset[str] | None:
    paths = raw.get("allowed_paths")
    if isinstance(paths, list) and paths and all(isinstance(p, str) for p in paths):
        return frozenset(paths)
    return None


def drifted_enabled_channel(
    candidate: Candidate, lenient: dict[str, dict[str, Any]]
) -> str:
    """Id enabled-канала того же PR/head_ref с дрейфом allowed_paths ("").

    Дрейф = валидный записанный набор путей, отличный от live Files API.
    Запись с ``allowed_paths: null`` или невалидным списком не считается
    дрейфом: там действует прежний контракт (legacy/null не переписываем).
    """
    live = frozenset(candidate.allowed_paths)
    if not live:
        return ""
    for channel_id, raw in sorted(lenient.items()):
        if not isinstance(raw, dict) or raw.get("repository") != candidate.repo:
            continue
        if raw.get("pr") != candidate.pr or raw.get("enabled") is not True:
            continue
        if raw.get("head_ref") != candidate.head_ref:
            continue
        recorded = _raw_path_set(raw)
        if recorded is None or recorded == live:
            continue
        return channel_id
    return ""


def live_paths_covered_by(
    candidate: Candidate,
    lenient: dict[str, dict[str, Any]],
    *,
    exclude: str = "",
) -> str:
    """Канал (любой enabled/disabled), уже покрывающий live-набор путей PR.

    Проверяются записи того же repository с тем же pr или head_ref: при
    совпадающем наборе путей (или null/битом allowed_paths) второй канал с
    тем же набором дал бы E-DUP-PR/HEAD, а не W-DUP (``_duplicate_finding``).
    """
    live = frozenset(candidate.allowed_paths)
    if not live:
        return ""
    for channel_id, raw in sorted(lenient.items()):
        if channel_id == exclude or not isinstance(raw, dict):
            continue
        if raw.get("repository") != candidate.repo:
            continue
        same_pr = (
            raw.get("pr") == candidate.pr
            and not isinstance(raw.get("pr"), bool)
        )
        same_head = raw.get("head_ref") == candidate.head_ref
        if not (same_pr or same_head):
            continue
        recorded = _raw_path_set(raw)
        if recorded is None or recorded == live:
            return channel_id
    return ""


def superseded_drift_existing(
    candidate: Candidate, lenient: dict[str, dict[str, Any]]
) -> str:
    """Id существующего enabled-канала того же PR с дрейфом allowed_paths.

    Возвращает "" если дрейфа нет: канала на (repo, pr) нет, он disabled,
    head_ref отличается, наборы путей совпадают/невалидны или live-набор
    уже покрыт любым каналом того же (repo, pr)/(repo, head_ref) — тогда
    действует прежний запрет (E-DUP/перезаписи).  Новый superseded-канал
    допустим только при попарно различных наборах путей (семантика W-DUP
    из ``_duplicate_finding``): merger сравнивает file-set PR точно.
    """
    drifted = drifted_enabled_channel(candidate, lenient)
    if not drifted:
        return ""
    if live_paths_covered_by(candidate, lenient, exclude=drifted):
        return ""
    return drifted


# -------------------------------------------------------------------- manifest
@dataclass
class ManifestBlock:
    channel_id: str
    start: int
    end: int


class PolicyManifest:
    """Текст манифеста + spans каналов (комментарии сохраняются как есть)."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        try:
            self.text = _read_bounded_text(self.path)
        except (OSError, UnicodeDecodeError) as exc:
            raise ChannelGenError(f"cannot read manifest {self.path}: {exc}") from exc
        self.lines = self.text.splitlines()
        self.blocks = self._parse_blocks()

    @classmethod
    def from_text(cls, text: str, path: Path | str) -> "PolicyManifest":
        """Манифест из готового текста (цепочки текстовых правок без записи)."""
        obj = cls.__new__(cls)
        obj.path = Path(path)
        obj.text = text
        obj.lines = text.splitlines()
        obj.blocks = obj._parse_blocks()
        return obj

    def _parse_blocks(self) -> list[ManifestBlock]:
        channels_line: int | None = None
        for index, line in enumerate(self.lines):
            if not line.startswith(" ") and line.strip() == "channels:":
                channels_line = index
                break
        if channels_line is None:
            return []
        blocks: list[ManifestBlock] = []
        for index in range(channels_line + 1, len(self.lines)):
            match = BLOCK_ID_RE.match(self.lines[index])
            if not match:
                continue
            if blocks:
                blocks[-1].end = index
            blocks.append(ManifestBlock(match.group(1), index, len(self.lines)))
        return blocks

    def raw_ids(self) -> list[str]:
        return [block.channel_id for block in self.blocks]

    def block(self, channel_id: str) -> ManifestBlock | None:
        for block in self.blocks:
            if block.channel_id == channel_id:
                return block
        return None

    def policies(self) -> dict[str, ChannelPolicy]:
        # load_policy читает файл bounded/no-follow (см. manual_dev_merge).
        return load_policy(self.path)

    def lenient_channels(self) -> dict[str, dict[str, Any]]:
        """YAML без strict schema: для scan/duplicates, даже если schema битая."""
        try:
            raw = yaml.safe_load(self.text)
        except (yaml.YAMLError, RecursionError):
            # RecursionError — глубокая вложенность YAML: lenient-разбор
            # используется для scan/дублей и не должен ронять процесс.
            return {}
        if not isinstance(raw, dict):
            return {}
        channels = raw.get("channels")
        if not isinstance(channels, dict):
            return {}
        return {
            str(channel_id): policy
            for channel_id, policy in channels.items()
            if isinstance(policy, dict)
        }

    def marker(self, channel_id: str) -> str | None:
        """Backlog-маркер ``# enabled-on-merged: ...`` перед строкой enabled."""
        block = self.block(channel_id)
        if block is None:
            return None
        for line in self.lines[block.start : block.end]:
            if ENABLED_LINE_RE.match(line):
                break
            match = BACKLOG_MARKER_RE.search(line)
            if match:
                return match.group(1).strip()
        return None

    def verified_head(self, channel_id: str) -> str | None:
        block = self.block(channel_id)
        if block is None:
            return None
        for line in self.lines[block.start : block.end]:
            match = VERIFIED_HEAD_RE.search(line)
            if match:
                return match.group(1)
        return None

    def audit_run_lines(self, channel_id: str) -> list[str] | None:
        """Строки аудит-комментария канала (якорь + продолжения §5.2).

        None, если в блоке нет якоря аудита (``Verified head``/``Self-channel``).
        Run определяется тем же правилом, что и при обновлении комментария,
        поэтому список совпадает с тем, что заменит ``with_verified_comment``.
        """
        block = self.block(channel_id)
        if block is None:
            return None
        end = min(block.end, len(self.lines))
        for index in range(block.start, end):
            line = self.lines[index]
            if ENABLED_LINE_RE.match(line):
                break
            if VERIFIED_HEAD_RE.search(line) or SELF_AUDIT_RE.search(line):
                run_end = self._audit_run_end(self.lines, index, end)
                return self.lines[index : run_end + 1]
        return None

    # ------------------------------------------------------------ text edits
    @staticmethod
    def _joined(lines: list[str], *, trailing_newline: bool) -> str:
        return "\n".join(lines) + ("\n" if trailing_newline else "")

    def with_appended_block(self, block: str) -> str:
        """Новый текст с блоком в конце ``channels:`` (перед EOF).

        Гарантируется ровно одна пустая строка между последним блоком и
        новым (§6.2); остальные байты не пересочиняются (I11).
        """
        text = self.text if self.text.endswith("\n") else self.text + "\n"
        return text.rstrip("\n") + "\n\n" + block + "\n"

    def with_appended_blocks(self, blocks: Sequence[str]) -> str:
        if not blocks:
            return self.text
        return self.with_appended_block("\n\n".join(blocks))

    @staticmethod
    def _audit_run_end(lines: list[str], start: int, stop: int) -> int:
        """Последняя строка аудит-комментария (включительно), начиная с start.

        Продолжением считаются только жёстко перенесённые строки (предыдущая
        ровно по бюджету §5.2) или строки, начинающиеся с известного сегмента
        аудита.  Посторонний комментарий (например, заметка владельца после
        аудита) завершает run и не удаляется.
        """
        budget = AUDIT_LINE_LIMIT - len("    # ")
        end = start
        previous = lines[start].lstrip()[1:].lstrip()
        for index in range(start + 1, stop):
            line = lines[index]
            stripped = line.lstrip()
            if not stripped.startswith("#") or AUDIT_RUN_STOP_RE.search(line):
                break
            content = stripped[1:].lstrip()
            # Жёсткий перенос: предыдущая строка или сама текущая ровно по
            # бюджету §5.2; иначе продолжаем только известный сегмент аудита.
            if (
                len(previous) != budget
                and len(content) != budget
                and not content.startswith(AUDIT_SEGMENT_PREFIXES)
            ):
                break
            end = index
            previous = content
        return end

    def with_verified_comment(
        self, channel_id: str, comment_lines: Sequence[str]
    ) -> str:
        """Обновить только аудит-комментарий блока.

        Аудит-комментарий — непрерывный run ``#``-строк от строки с
        ``Verified head`` (старые записи) или ``Self-channel for #N`` (новые
        self-записи), включая строки-продолжения переполнения (§5.2), до
        ``enabled:``/чужого якоря (``Disabled:``/``enabled-on-merged:``) или
        постороннего комментария.  Прочие комментарии, порядок полей и
        соседние блоки сохраняются байт-в-байт (§3.5, I6).  Нет строки
        аудита → вставка перед ``enabled:``.
        """
        block = self.block(channel_id)
        if block is None:
            raise ChannelGenError(f"channel {channel_id!r} not found in manifest")
        lines = list(self.lines)
        end = min(block.end, len(lines))
        enabled_index: int | None = None
        verified_start: int | None = None
        for index in range(block.start, end):
            if ENABLED_LINE_RE.match(lines[index]):
                enabled_index = index
                break
            if verified_start is None and (
                VERIFIED_HEAD_RE.search(lines[index])
                or SELF_AUDIT_RE.search(lines[index])
            ):
                verified_start = index
        if enabled_index is None:
            raise ChannelGenError(
                f"channel {channel_id!r}: enabled line not found; refusing to edit"
            )
        verified_end = verified_start
        if verified_start is not None:
            verified_end = self._audit_run_end(lines, verified_start, enabled_index)
        inserted = False
        out: list[str] = []
        for index, line in enumerate(lines):
            if verified_start is not None and verified_start < index <= verified_end:
                continue  # старые строки аудита (включая продолжения)
            if not inserted and verified_start is not None and index == verified_start:
                out.extend(comment_lines)
                inserted = True
                continue
            if not inserted and verified_start is None and index == enabled_index:
                out.extend(comment_lines)
                inserted = True
            out.append(line)
        if not inserted:  # pragma: no cover - verified/enabled всегда найдены
            raise ChannelGenError(
                f"channel {channel_id!r}: audit comment anchor lost; refusing to edit"
            )
        return self._joined(out, trailing_newline=self.text.endswith("\n"))

    def with_head_ref(self, channel_id: str, head_ref: str) -> str:
        """Заменить ровно строку ``head_ref:`` внутри блока (--update-branch)."""
        block = self.block(channel_id)
        if block is None:
            raise ChannelGenError(f"channel {channel_id!r} not found in manifest")
        lines = list(self.lines)
        for index in range(block.start, min(block.end, len(lines))):
            match = re.match(r"^(\s{4})head_ref:.*$", lines[index])
            if match:
                lines[index] = f"{match.group(1)}head_ref: {head_ref}"
                return self._joined(lines, trailing_newline=self.text.endswith("\n"))
        raise ChannelGenError(
            f"channel {channel_id!r}: head_ref line not found; refusing to edit"
        )

    def with_disabled(self, channel_id: str, comment_line: str) -> str:
        """``enabled: true`` → audit-комментарий + ``enabled: false`` (I6).

        Меняется ровно строка enabled и вставляется одна ``#``-строка перед
        ней; остальные байты блока и соседних блоков сохраняются.  Уже
        disabled-запись возвращается без изменений (идемпотентность).
        """
        block = self.block(channel_id)
        if block is None:
            raise ChannelGenError(f"channel {channel_id!r} not found in manifest")
        lines = list(self.lines)
        for index in range(block.start, min(block.end, len(lines))):
            match = ENABLED_LINE_RE.match(lines[index])
            if not match:
                continue
            if match.group(1) == "false":
                return self.text
            lines[index] = lines[index].replace("enabled: true", "enabled: false")
            lines.insert(index, comment_line)
            return self._joined(lines, trailing_newline=self.text.endswith("\n"))
        raise ChannelGenError(
            f"channel {channel_id!r}: enabled line not found; refusing to edit"
        )


def _duplicate_finding(
    kind: str,
    lenient: dict[str, dict[str, Any]],
    ids: list[str],
    detail: str,
) -> Finding:
    """Дубликат repo+PR / repo+head: error либо warning для superseded-записи.

    ``policy_ref`` не может править существующие main-каналы, поэтому дрейф
    файлового набора PR оставляет старую запись и требует новой. Merger
    сравнивает ``allowed_paths`` с файлами PR точно (``check_path_policy``:
    ``set(names) != set(allowed_paths)`` -> отказ), а dispatch несёт exact
    ``expected_head_sha``: при попарно различных наборах путей для одного PR
    на одном head сматчиться может максимум одна запись. Это не
    двусмысленность dispatch, а исторический дубль -- предупреждаем, а не
    блокируем CI; W ничего не разрешает сверх той единственной записи.
    Совпадающие наборы и ``null``/битые ``allowed_paths`` остаются ``E-DUP``:
    там записи для merger'а действительно неразличимы.
    """
    path_sets: set[frozenset[str] | None] = set()
    for channel_id in ids:
        paths = lenient[channel_id].get("allowed_paths")
        if isinstance(paths, list) and all(isinstance(p, str) for p in paths):
            path_sets.add(frozenset(paths))
        else:
            path_sets.add(None)
    if None in path_sets or len(path_sets) < len(ids):
        return Finding(f"E-DUP-{kind}", ids[0], detail)
    return Finding(
        f"W-DUP-{kind}",
        ids[0],
        detail
        + " (superseded record: allowed_paths differ; the merger matches the"
        " exact PR file set, so at most one can match)",
        advisory=True,
    )


def duplicate_findings(manifest: PolicyManifest) -> list[Finding]:
    """E-DUP-ID/PR/HEAD по сырому тексту манифеста (без live API).

    ``E-DUP-ID``: повтор ключа (PyYAML молча оставляет последний).
    ``E-DUP-PR``/``E-DUP-HEAD``: разные каналы на один repository+pr/head_ref;
    при попарно различных ``allowed_paths`` это исторический superseded-дубль
    -- W-DUP (только предупреждение, exit 0): exact-match merger всё равно
    не даст сматчиться больше одной записи, права не расширяются.
    """
    findings: list[Finding] = []
    for channel_id, count in sorted(Counter(manifest.raw_ids()).items()):
        if count > 1:
            findings.append(
                Finding(
                    "E-DUP-ID",
                    channel_id,
                    f"channel key repeated {count} times in raw text "
                    "(PyYAML keeps the last one)",
                )
            )
    lenient = manifest.lenient_channels()
    by_pr: dict[tuple[str, int], list[str]] = {}
    by_head: dict[tuple[str, str], list[str]] = {}
    for channel_id, raw in sorted(lenient.items()):
        repo = raw.get("repository")
        number = raw.get("pr")
        head_ref = raw.get("head_ref")
        if not isinstance(repo, str):
            continue
        if isinstance(number, int) and not isinstance(number, bool):
            by_pr.setdefault((repo, number), []).append(channel_id)
        if isinstance(head_ref, str) and head_ref:
            by_head.setdefault((repo, head_ref), []).append(channel_id)
    for (repo, number), ids in sorted(by_pr.items()):
        if len(ids) > 1:
            findings.append(
                _duplicate_finding(
                    "PR",
                    lenient,
                    ids,
                    f"channels {', '.join(sorted(ids))} share "
                    f"repository={repo} pr={number}",
                )
            )
    for (repo, head_ref), ids in sorted(by_head.items()):
        if len(ids) > 1:
            findings.append(
                _duplicate_finding(
                    "HEAD",
                    lenient,
                    ids,
                    f"channels {', '.join(sorted(ids))} share "
                    f"repository={repo} head_ref={head_ref}",
                )
            )
    return findings


# ------------------------------------------------------------------ guard test
def string_literals(text: str, base: int = 0) -> list[tuple[str, int, int]]:
    """Строковые литералы вне комментариев: ``(content, start, end)``.

    Одно- и многострочные (triple-quoted) строки; escape-последовательности
    учитываются.  Комментарии целиком пропускаются: ``#``-хвост не даёт
    ложных id (§5.4, парсер вместо догадки о формате).
    """
    out: list[tuple[str, int, int]] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "#":
            newline = text.find("\n", index)
            index = length if newline == -1 else newline + 1
            continue
        if char in "\"'":
            if text[index : index + 3] == char * 3:
                closing = text.find(char * 3, index + 3)
                if closing == -1:
                    break
                out.append(
                    (text[index + 3 : closing], base + index, base + closing + 3)
                )
                index = closing + 3
                continue
            cursor = index + 1
            while cursor < length:
                if text[cursor] == "\\":
                    cursor += 2
                    continue
                if text[cursor] == char or text[cursor] == "\n":
                    break
                cursor += 1
            if cursor < length and text[cursor] == char:
                out.append(
                    (text[index + 1 : cursor], base + index, base + cursor + 1)
                )
                index = cursor + 1
            else:  # незакрытая строка: пропустить без падения
                index = cursor + 1
            continue
        index += 1
    return out


def _expected_literal_span(text: str, name: str) -> tuple[int, int] | None:
    """Span ожидаемого множества в тесте ``name``: якорь + баланс скобок (§5.4).

    Ожидаемый литерал идёт после ``set(POLICIES)``/comprehension, поэтому из
    групп с максимумом строковых литералов берётся единственная; tie двух
    групп (неоднозначность) или отсутствие групп → None, файл не редактируется.
    """
    match = re.search(rf"^(\s*)def {re.escape(name)}\(", text, re.MULTILINE)
    if not match:
        return None
    indent = match.group(1)
    start = match.end()
    following = re.search(
        rf"^{indent}(?:def |class )", text[start:], re.MULTILINE
    )
    end = start + following.start() if following else len(text)
    best: tuple[int, int] | None = None
    best_ids = -1
    ambiguous = False
    for open_index, close_index in balanced_groups(text[start:end], base=start):
        count = len(string_literals(text[open_index:close_index]))
        if count > best_ids:
            best = (open_index, close_index)
            best_ids = count
            ambiguous = False
        elif count == best_ids:
            if count > 0:
                ambiguous = True
            else:
                # Tie пустых групп: ожидаемый литерал идёт после comprehension,
                # поэтому last-wins (пустое множество остаётся редактируемым).
                best = (open_index, close_index)
    if ambiguous:
        return None
    return best


def _literal_elements(text: str, name: str) -> set[str] | None:
    """Элементы ожидаемого множества через AST, а не literal-скан (§5.4).

    Implicit concatenation соседних литералов даёт ОДИН элемент-склейку:
    подстрочный скан видит оба id и ``compile`` проходит, AST — нет.
    ``None``: span не найден или выражение не set-литерал строковых констант.
    """
    span = _expected_literal_span(text, name)
    if span is None:
        return None
    try:
        node = ast.parse(text[span[0] : span[1]], mode="eval").body
    except SyntaxError:
        return None
    if not isinstance(node, ast.Set):
        return None
    elements: set[str] = set()
    for element in node.elts:
        if not (isinstance(element, ast.Constant) and isinstance(element.value, str)):
            return None
        elements.add(element.value)
    return elements


def _separate_before_insert(inner: str, offset: int) -> tuple[str, int]:
    """Запятая между предыдущим литералом и точкой вставки (§5.4).

    Без неё соседние строковые литералы склеиваются в ОДИН элемент
    (implicit concatenation): literal-скан видит оба id, а множество содержит
    склейку.  Комментарий разделителем не считается.
    """
    preceding = string_literals(inner[:offset])
    if not preceding:
        return inner, offset
    _, _, literal_end = preceding[-1]
    code = re.sub(r"#[^\n]*", "", inner[literal_end:offset])
    if "," in code:
        return inner, offset
    return inner[:literal_end] + "," + inner[literal_end:], offset + 1


def guard_add_id(text: str, test_name: str, new_id: str) -> str:
    """Текст guard-теста с ``new_id`` в ожидаемом множестве ``test_name``.

    Все существующие id отсортированы → вставка в отсортированную позицию,
    иначе в конец литерала (§5.4).  Формат новой строки копирует отступ,
    кавычки и запятую соседних строк.  Уже присутствует → текст без изменений.
    """
    span = _expected_literal_span(text, test_name)
    if span is None:
        raise ChannelGenError(
            f"cannot locate expected-set literal in {test_name}; "
            "guard file is left unchanged (fail-closed)"
        )
    open_index, close_index = span
    inner = text[open_index + 1 : close_index]
    matches = string_literals(inner)
    ids = [content for content, _, _ in matches]
    if new_id in ids:
        return text
    if "\n" not in inner:
        if not matches:
            # Пустой inline ``{}``: сплайс потерял бы закрывающую скобку и дал
            # битый Python (``{"id")``); отказ до вставки (§5.4 п.5).
            raise ChannelGenError(
                "empty inline expected-set literal; refusing to edit "
                "(guard file is left unchanged)"
            )
        # Inline-литерал вида {"a", "b"}: сплайс в одну строку.
        spliced = _splice_inline_literal(inner, matches, new_id)
        return text[: open_index + 1] + spliced + text[close_index:]
    line_starts = [0] + [match.end() for match in re.finditer("\n", inner)]
    id_lines: list[int] = []
    seen: set[int] = set()
    for _, literal_start, _ in matches:
        line_index = bisect.bisect_right(line_starts, literal_start) - 1
        if line_index not in seen:
            seen.add(line_index)
            id_lines.append(line_index)
    if not ids:
        # Пустой многострочный литерал: indent closing-строки + 4; пустые
        # строки между ``{`` и закрывающей не сохраняются.
        tail = inner[line_starts[-1] :] if line_starts else ""
        indent = re.match(r"[ \t]*", tail).group(0) + "    "
        new_line = f'{indent}"{new_id}",'
        stripped_lead = inner.lstrip("\n")
        skipped = len(inner) - len(stripped_lead)
        inner = "\n" * min(skipped, 1) + new_line + "\n" + stripped_lead
        return text[: open_index + 1] + inner + text[close_index:]
    last_line = id_lines[-1]
    last_end = (
        line_starts[last_line + 1]
        if last_line + 1 < len(line_starts)
        else len(inner)
    )
    template = inner[line_starts[last_line] : last_end]
    template_match = re.match(r"^([ \t]*)(['\"])", template)
    if template_match:
        indent, quote = template_match.group(1), template_match.group(2)
    else:  # pragma: no cover - соседняя строка всегда цитирована
        indent, quote = "                ", '"'
    new_line = f"{indent}{quote}{new_id}{quote},"
    target: int | None = None
    if ids == sorted(ids):
        target = next(
            (
                line_index
                for existing_id, line_index in zip(ids, id_lines)
                if existing_id > new_id
            ),
            None,
        )
    if target is not None:
        offset = line_starts[target]
    else:
        # Вставка после последнего элемента: если закрывающая скобка на той же
        # строке, вставляем перед ней, а не после неё.
        offset = last_end if last_end < len(inner) else len(inner) - 1
    inner, offset = _separate_before_insert(inner, offset)
    prefix = "" if offset == 0 or inner[offset - 1] == "\n" else "\n"
    inner = inner[:offset] + prefix + new_line + "\n" + inner[offset:]
    result = text[: open_index + 1] + inner + text[close_index:]
    elements = _literal_elements(result, test_name)
    expected = set(ids) | {new_id}
    if elements is None or expected - elements:
        raise ChannelGenError(
            f"guard_add_id: ids {sorted(expected - (elements or set()))} would "
            f"not be separate elements of {test_name} after edit (implicit "
            "string concatenation?); guard file is left unchanged (fail-closed)"
        )
    return result


def _splice_inline_literal(
    inner: str, matches: list[tuple[str, int, int]], new_id: str
) -> str:
    if not matches:
        return f'"{new_id}"'
    ids = [content for content, _, _ in matches]
    if ids == sorted(ids):
        for (_, start, _), existing_id in zip(matches, ids):
            if existing_id > new_id:
                return inner[:start] + f'"{new_id}", ' + inner[start:]
    _, _, end = matches[-1]
    if inner[end : end + 1] == ",":
        return inner[: end + 1] + f' "{new_id}"' + inner[end + 1 :]
    return inner[:end] + f', "{new_id}"' + inner[end :]


def guard_remove_id(text: str, test_name: str, old_id: str) -> str:
    """Убрать ``old_id`` из ожидаемого множества ``test_name`` (§5.4).

    Удаляется ровно литерал и одна соседняя запятая (или вся строка, если
    литерал на ней один).  Отсутствующий id → текст без изменений.  Результат
    обязан остаться set-литералом строк без ``old_id``, иначе отказ.
    """
    span = _expected_literal_span(text, test_name)
    if span is None:
        raise ChannelGenError(
            f"cannot locate expected-set literal in {test_name}; "
            "guard file is left unchanged (fail-closed)"
        )
    open_index, close_index = span
    inner = text[open_index + 1 : close_index]
    target = next(
        ((content, start, end) for content, start, end in string_literals(inner)
         if content == old_id),
        None,
    )
    if target is None:
        return text
    _, start, end = target
    line_start = inner.rfind("\n", 0, start) + 1
    line_end = inner.find("\n", end)
    if line_end == -1:
        line_end = len(inner)
    line = inner[line_start:line_end]
    if re.fullmatch(rf"['\"]{re.escape(old_id)}['\"]\s*,?", line.strip()):
        remove_start, remove_end = line_start, min(line_end + 1, len(inner))
    else:
        remove_start, remove_end = start, end
        after = remove_end
        while after < len(inner) and inner[after] in " \t":
            after += 1
        if after < len(inner) and inner[after] == ",":
            remove_end = after + 1
        else:
            before = remove_start - 1
            while before >= 0 and inner[before] in " \t":
                before -= 1
            if before >= 0 and inner[before] == ",":
                remove_start = before
    new_inner = inner[:remove_start] + inner[remove_end:]
    result = text[: open_index + 1] + new_inner + text[close_index:]
    elements = _literal_elements(result, test_name)
    if elements is None or old_id in elements:
        raise ChannelGenError(
            f"guard_remove_id: {old_id!r} would not be removed cleanly from "
            f"{test_name}; guard file is left unchanged (fail-closed)"
        )
    return result


# Точечные assert'ы enabled: только exact channel-объект, AST вместо regex.
# Формы: ``assertTrue(<chan>.enabled)``, ``assertFalse(<chan>.enabled)``,
# ``self.assertTrue(<chan>.enabled)`` (в т.ч. многострочные вызовы), где
# ``<chan>`` -- ``POLICIES["id"]`` или локальный alias ``x = POLICIES["id"]``
# в той же области видимости. Alias с несколькими id (переприсвоение) и
# неразрешённые имена не трогаются: лучше no-op, чем чужая правка.
ASSERT_CALL_NAMES = ("assertTrue", "assertFalse")
_SCOPE_NODES = (
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.Lambda,
    ast.ClassDef,
    ast.Module,
)


@dataclass(frozen=True)
class ChannelAssert:
    """Найденный top-level assert ``<chan>.enabled`` exact-канала."""

    channel_id: str
    enabled: bool
    line: int  # 0-based
    start: int  # колонки имени assertTrue/assertFalse в строке
    end: int


def _policy_literal_id(expr: ast.AST) -> str | None:
    """``POLICIES["id"]`` -> id; иначе None (только точный литерал)."""
    if (
        isinstance(expr, ast.Subscript)
        and isinstance(expr.value, ast.Name)
        and expr.value.id == "POLICIES"
        and isinstance(expr.slice, ast.Constant)
        and isinstance(expr.slice.value, str)
    ):
        return expr.slice.value
    return None


def _scope_policy_aliases(node: ast.AST) -> dict[str, set[str]]:
    """Alias -> channel id из присваиваний этой области (без вложенных def)."""
    aliases: dict[str, set[str]] = {}

    def walk(current: ast.AST) -> None:
        for child in ast.iter_child_nodes(current):
            if isinstance(child, _SCOPE_NODES):
                continue  # вложенная область -- свои alias'ы
            if isinstance(child, (ast.Assign, ast.AnnAssign)):
                targets = (
                    child.targets
                    if isinstance(child, ast.Assign)
                    else [child.target]
                )
                channel_id = _policy_literal_id(child.value)
                if channel_id is not None:
                    for target in targets:
                        if isinstance(target, ast.Name):
                            aliases.setdefault(target.id, set()).add(channel_id)
            walk(child)

    walk(node)
    return aliases


def _resolve_policy_expr(
    expr: ast.AST, scopes: Sequence[dict[str, set[str]]]
) -> str | None:
    """Channel id выражения: прямой литерал или однозначный alias."""
    direct = _policy_literal_id(expr)
    if direct is not None:
        return direct
    if isinstance(expr, ast.Name):
        for aliases in reversed(scopes):  # ближайшая область первой
            if expr.id in aliases:
                ids = aliases[expr.id]
                return next(iter(ids)) if len(ids) == 1 else None
    return None


def _enabled_assert_call(node: ast.AST) -> tuple[ast.Call, str, ast.AST] | None:
    """Top-level ``assertTrue/assertFalse(<chan>.enabled[, msg])`` -> части."""
    if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)):
        return None
    call = node.value
    func = call.func
    if isinstance(func, ast.Name) and func.id in ASSERT_CALL_NAMES:
        name = func.id
    elif (
        isinstance(func, ast.Attribute)
        and func.attr in ASSERT_CALL_NAMES
        and isinstance(func.value, ast.Name)
        and func.value.id == "self"
    ):
        name = func.attr
    else:
        return None
    if not call.args:
        return None
    first = call.args[0]
    if not (isinstance(first, ast.Attribute) and first.attr == "enabled"):
        return None
    return call, name, first.value


def channel_asserts(text: str) -> list[ChannelAssert]:
    """Все exact-channel assert'ы enabled в тексте (AST, scope-aware).

    Невалидный Python -- ChannelGenError (fail-closed): guard-файл обязан
    парситься, иначе правка была бы догадкой.
    """
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        raise ChannelGenError(f"guard assert scan: не парсится: {exc}") from exc
    found: list[ChannelAssert] = []

    def visit(node: ast.AST, scopes: list[dict[str, set[str]]]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, _SCOPE_NODES):
                visit(child, scopes + [_scope_policy_aliases(child)])
                continue
            match = _enabled_assert_call(child)
            if match is not None:
                call, name, channel_expr = match
                channel_id = _resolve_policy_expr(channel_expr, scopes)
                func = call.func
                if channel_id is not None:
                    if (
                        func.end_lineno != func.lineno
                        or func.end_col_offset is None
                    ):
                        raise ChannelGenError(
                            f"guard assert scan: имя {name!r} разбито по "
                            f"строкам (строка {func.lineno}); правка невозможна"
                        )
                    start = func.end_col_offset - len(name)
                    found.append(
                        ChannelAssert(
                            channel_id=channel_id,
                            enabled=name == "assertTrue",
                            line=func.lineno - 1,
                            start=start,
                            end=func.end_col_offset,
                        )
                    )
            visit(child, scopes)

    visit(tree, [_scope_policy_aliases(tree)])
    return found


def guard_set_asserts(text: str, expected: dict[str, bool]) -> str:
    """Точечные assert'ы каналов -> ``expected``; идемпотентно.

    Меняется только имя ``assertTrue``/``assertFalse`` у assert'ов exact-канала
    из ``expected``; остальной текст (включая чужие каналы и форматирование)
    не трогается. Уже совпадающий assert -- no-op, поэтому повторный прогон
    ничего не меняет.
    """
    if not expected:
        return text
    lines = text.splitlines(keepends=True)
    edits: list[tuple[int, int, int, str]] = []
    for site in channel_asserts(text):
        want = expected.get(site.channel_id)
        if want is None or site.enabled == want:
            continue
        current = "assertTrue" if site.enabled else "assertFalse"
        replacement = "assertTrue" if want else "assertFalse"
        line = lines[site.line]
        if line[site.start : site.end] != current:
            raise ChannelGenError(
                f"guard_set_assert: {site.channel_id!r}: ожидался "
                f"{current!r} на строке {site.line + 1}, найдено "
                f"{line[site.start : site.end]!r}; файл не изменён"
            )
        edits.append((site.line, site.start, site.end, replacement))
    for line_no, start, end, replacement in sorted(edits, reverse=True):
        lines[line_no] = lines[line_no][:start] + replacement + lines[line_no][end:]
    return "".join(lines)


def guard_assert_states(text: str) -> dict[str, set[bool]]:
    """Channel id -> множество asserted enabled-значений (для validation)."""
    states: dict[str, set[bool]] = {}
    for site in channel_asserts(text):
        states.setdefault(site.channel_id, set()).add(site.enabled)
    return states


# Счётчики рядом с guard-множествами (len(POLICIES) и enabled-sum):
# при добавлении каналов они обязаны расти вместе с манифестом, иначе
# guard-тест падает на native CI.
LEN_POLICIES_ASSERT_RE = re.compile(r"(len\(POLICIES\)\s*,\s*)(\d+)")
ENABLED_SUM_ASSERT_RE = re.compile(
    r"(sum\(1\s+for\s+\w+\s+in\s+POLICIES\.values\(\)\s+if\s+\w+\.enabled\)\s*,\s*)(\d+)"
)


def guard_bump_counts(text: str, total_delta: int, enabled_delta: int) -> str:
    """Поднять счётчики ``len(POLICIES)``/enabled-sum на дельту добавлений.

    Нет соответствующих assert'ов → текст без изменений (фикстуры без
    счётчиков легальны).
    """

    def _bump(pattern: re.Pattern[str], delta: int) -> str:
        if delta == 0:
            return text

        def _sub(match: re.Match[str]) -> str:
            return f"{match.group(1)}{int(match.group(2)) + delta}"

        return pattern.sub(_sub, text)

    text = _bump(LEN_POLICIES_ASSERT_RE, total_delta)
    text = _bump(ENABLED_SUM_ASSERT_RE, enabled_delta)
    return text


def guard_set_assert(text: str, channel_id: str, enabled: bool) -> str:
    """Точечный assert канала: ``assertFalse`` ↔ ``assertTrue`` (§5.4 п.6).

    AST-форма ``guard_set_asserts``: ловит и ``POLICIES["id"].enabled``, и
    alias ``x = POLICIES["id"]`` (``x.enabled``), в т.ч. многострочные вызовы.
    """
    return guard_set_asserts(text, {channel_id: enabled})


class GuardTest:
    """Guard-множества из tests/test_manual_dev_merge.py (чтение + правки)."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        try:
            self.text = _read_bounded_text(self.path)
        except FileNotFoundError:
            self.text = None
        except (OSError, UnicodeDecodeError) as exc:
            raise ChannelGenError(f"cannot read guard {self.path}: {exc}") from exc

    @property
    def exists(self) -> bool:
        return self.text is not None

    def literal_ids(self, name: str) -> set[str] | None:
        """Id из ожидаемого множества функции ``name`` (без AST-unparse)."""
        if self.text is None:
            return None
        span = _expected_literal_span(self.text, name)
        if span is None:
            return None
        # Пустой литерал — легитимное значение (например, все каналы disabled):
        # set() != None и не должен превращаться в «cannot parse».
        return {
            content
            for content, _, _ in string_literals(self.text[span[0] : span[1]])
        }

    def element_ids(self, name: str) -> set[str] | None:
        """Отдельные элементы множества через AST: ловит implicit concatenation.

        Literal-скан видит ``"a" "b"`` как два id, хотя множество содержит один
        склеенный элемент ``ab``; AST возвращает фактические элементы.
        """
        if self.text is None:
            return None
        return _literal_elements(self.text, name)

    def add_id(self, test_name: str, new_id: str) -> str:
        """Новый текст файла с ``new_id`` в множестве ``test_name``."""
        if self.text is None:
            raise ChannelGenError(f"guard test missing: {self.path}")
        return guard_add_id(self.text, test_name, new_id)

    def set_assert(self, channel_id: str, enabled: bool) -> str:
        """Новый текст файла с флипом точечного assert канала."""
        if self.text is None:
            raise ChannelGenError(f"guard test missing: {self.path}")
        return guard_set_assert(self.text, channel_id, enabled)


# ------------------------------------------------------------------ generator
class ChannelGen:
    """scan/check поверх read-only api, манифеста и guard-теста."""

    def __init__(
        self,
        api: ApiCache | None,
        manifest: PolicyManifest,
        guard: GuardTest | None = None,
        *,
        native_override: Sequence[str] = (),
        channel_id_override: str | None = None,
    ) -> None:
        self.api = api
        self.manifest = manifest
        self.guard = guard
        self.native_override = tuple(native_override)
        self.channel_id_override = channel_id_override

    def native_for(self, repo: str) -> tuple[str, ...]:
        if self.native_override:
            return self.native_override
        try:
            return NATIVE_CHECKS[repo]
        except KeyError:
            raise ChannelGenError(
                f"неизвестный repo {repo!r}: передайте --native-check (fail-closed)"
            ) from None

    # ------------------------------------------------------------------ scan
    def _manifest_index(
        self,
    ) -> tuple[
        dict[tuple[str, int], str],
        dict[tuple[str, str], list[str]],
        dict[str, tuple[str, int]],
    ]:
        by_pr: dict[tuple[str, int], str] = {}
        by_head: dict[tuple[str, str], list[str]] = {}
        by_id: dict[str, tuple[str, int]] = {}
        for channel_id, raw in self.manifest.lenient_channels().items():
            repo = raw.get("repository")
            number = raw.get("pr")
            head_ref = raw.get("head_ref")
            if not isinstance(repo, str):
                continue
            valid_pr = (
                isinstance(number, int) and not isinstance(number, bool) and number > 0
            )
            if valid_pr:
                by_pr.setdefault((repo, number), channel_id)
            # by_id занимается и malformed-записью (sentinel -1): иначе live PR
            # молча получил бы занятый id без предупреждения об id-collision.
            by_id.setdefault(channel_id, (repo, number if valid_pr else -1))
            if isinstance(head_ref, str) and head_ref:
                by_head.setdefault((repo, head_ref), []).append(channel_id)
        return by_pr, by_head, by_id

    def _classify(
        self,
        repo: str,
        pr: dict[str, Any],
        native_checks: Sequence[str],
        by_pr: dict[tuple[str, int], str],
        by_head: dict[tuple[str, str], list[str]],
        by_id: dict[str, tuple[str, int]],
    ) -> Candidate:
        if self.api is None:
            raise ChannelGenError("scan требует GitHub API")
        number = _pull_number(pr)
        head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
        base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
        head_ref = str(head.get("ref") or "")
        head_sha = str(head.get("sha") or "")
        base_ref = str(base.get("ref") or "")
        files = list_pull_files(self.api, repo, number)
        runs = latest_checks(list_check_runs(self.api, repo, head_sha)) if head_sha else {}
        native = {name: check_status(runs.get(name)) for name in native_checks}
        failures = [
            f"{name}={status}" for name, status in native.items() if status != "success"
        ]
        mergeable = pr.get("mergeable")
        mergeable_state = str(pr.get("mergeable_state") or "unknown")
        draft = bool(pr.get("draft"))
        title = str(pr.get("title") or "")
        body = str(pr.get("body") or "")
        state = str(pr.get("state") or "")
        issue = pr.get("issue")
        has_issue = issue not in (None, "")
        raw_labels = pr.get("labels")
        labels = (
            tuple(
                str(item.get("name")).strip()
                for item in raw_labels
                if isinstance(item, dict) and str(item.get("name") or "").strip()
            )
            if isinstance(raw_labels, list)
            else ()
        )

        warnings: list[str] = []
        if mergeable_state == "blocked":
            warnings.append("blocked")
        try:
            channel_id = channel_id_for(
                repo, number, existing=by_id, override=self.channel_id_override
            )
        except ChannelGenError:
            channel_id = f"{channel_slug(repo)}-{number}"
            warnings.append("id-collision")

        detail = ""
        existing = by_pr.get((repo, number))
        # head_ref занят другим PR? Свой же канал (same repo+pr) не дубль;
        # запись без валидного pr считается занятой (fail-closed).
        other_heads = [
            channel
            for channel in by_head.get((repo, head_ref), [])
            if by_id.get(channel, (repo, -1))[1] != number
        ]
        # Гейты merge-ready (open/non-draft/base main/mergeable/native/
        # context) считаются ВСЕГДА: для existing-канала с дрейфом
        # allowed_paths это gate_verdict для superseded-канала.
        if base_ref != "main":
            gate_verdict = "stacked"
            gate_detail = f"base={base_ref or 'missing'}"
        elif draft:
            gate_verdict = "draft"
            gate_detail = ""
        elif failures:
            gate_verdict = "missing-native"
            gate_detail = ", ".join(failures)
        elif (
            mergeable is not True
            or mergeable_state in BLOCKED_MERGEABLE_STATES
            or state != "open"
        ):
            gate_verdict = "not-mergeable"
            gate_detail = f"mergeable={mergeable!r} state={mergeable_state}"
            if state != "open":
                gate_detail += f" pr_state={state or 'missing'}"
        elif not has_issue and (not title.strip() or not body.strip()):
            gate_verdict = "missing-context"
            gate_detail = "empty PR title/body and no issue"
        else:
            gate_verdict = "candidate"
            gate_detail = ""
        # Приоритет строго по спецификации §3.2.
        if existing is not None:
            verdict = "existing"
            detail = existing
        elif other_heads:
            verdict = "duplicate-head"
            detail = ",".join(sorted(other_heads))
        else:
            verdict = gate_verdict
            detail = gate_detail

        return Candidate(
            channel_id=channel_id,
            repo=repo,
            pr=number,
            head_ref=head_ref,
            head_sha=head_sha,
            base_ref=base_ref,
            allowed_paths=tuple(files),
            native_checks=tuple(native_checks),
            native=native,
            mergeable=mergeable if isinstance(mergeable, bool) else None,
            mergeable_state=mergeable_state,
            state=str(pr.get("state") or ""),
            verdict=verdict,
            warnings=tuple(warnings),
            detail=detail,
            gate_verdict=gate_verdict,
            labels=labels,
        )

    def scan(
        self,
        repos: Sequence[str],
        prs: Sequence[int] = (),
        *,
        limit: int | None = None,
    ) -> list[Candidate]:
        if self.api is None:
            raise ChannelGenError("scan требует GitHub API")
        if prs and not repos:
            raise ChannelGenError("--pr требует хотя бы один --repo")
        by_pr, by_head, by_id = self._manifest_index()
        candidates: list[Candidate] = []
        for repo in repos:
            native = self.native_for(repo)
            if prs:
                numbers = list(prs)
            else:
                numbers = [
                    _pull_number(item) for item in list_open_pulls(self.api, repo)
                ]
            if limit is not None:
                numbers = numbers[: max(limit, 0)]
            for number in numbers:
                pr = get_pull(self.api, repo, number)
                candidates.append(
                    self._classify(repo, pr, native, by_pr, by_head, by_id)
                )
        return candidates

    # ----------------------------------------------------------------- check
    def check(
        self,
        *,
        offline: bool = False,
        strict: bool = False,
        all_records: bool = False,
        require_guard: bool = False,
        repos: Sequence[str] = (),
        prs: Sequence[int] = (),
    ) -> CheckResult:
        findings: list[Finding] = []
        manifest = self.manifest

        policies: dict[str, ChannelPolicy] | None
        try:
            policies = manifest.policies()
        except ManualDevMergeError as exc:
            findings.append(Finding("E-SCHEMA", "-", str(exc)))
            policies = None

        # E-DUP-ID/PR/HEAD по сырому тексту: PyYAML молча оставляет последний
        # дубль ключа, поэтому load_policy их не увидит.
        findings.extend(duplicate_findings(manifest))
        lenient = manifest.lenient_channels()

        for channel_id, raw in sorted(lenient.items()):
            enabled = raw.get("enabled") is True
            repo = raw.get("repository")
            if (
                enabled
                and isinstance(repo, str)
                and repo.split("/", 1)[-1].startswith(LEGACY_REPO_PREFIX)
            ):
                findings.append(
                    Finding(
                        "E-STALE-REPO",
                        channel_id,
                        f"enabled channel uses legacy repository name {repo}",
                    )
                )
            native = raw.get("native_checks")
            native_ok = (
                isinstance(native, list)
                and native
                and all(isinstance(name, str) for name in native)
                and len(set(native)) == len(native)
            )
            if not native_ok:
                findings.append(
                    Finding(
                        "E-NATIVE-EMPTY",
                        channel_id,
                        f"native_checks must be a non-empty unique list, got {native!r}",
                    )
                )
            paths = raw.get("allowed_paths")
            # Disabled audit-записи — замороженная история: unsorted paths там
            # не шумят в diff и не должны красить --strict CI (--all их включает).
            if (
                (enabled or all_records)
                and isinstance(paths, list)
                and all(isinstance(p, str) for p in paths)
            ):
                if list(paths) != sorted(set(paths)):
                    findings.append(
                        Finding(
                            "W-PATHS-UNSORTED",
                            channel_id,
                            "allowed_paths is not sorted/unique "
                            "(merger compares sets; noise in diff)",
                        )
                    )
            marker = manifest.marker(channel_id)
            if marker is not None and parse_backlog_marker(marker) is None:
                findings.append(
                    Finding(
                        "E-BACKLOG-MARKER",
                        channel_id,
                        "enabled-on-merged marker must contain a reason, "
                        "'owner <name>' and a YYYY-MM-DD date: "
                        f"{marker!r}",
                    )
                )

        findings.extend(self._guard_findings(policies, require_guard=require_guard))

        if not offline:
            if policies is None:
                # Live-проверки без валидной схемы неоднозначны: E-SCHEMA уже
                # всё объясняет, дальше не угадываем.
                return CheckResult(findings, strict)
            findings.extend(
                self._live_findings(
                    policies, all_records=all_records, repos=repos, prs=prs
                )
            )
        return CheckResult(findings, strict)

    def _guard_findings(
        self,
        policies: dict[str, ChannelPolicy] | None,
        *,
        require_guard: bool,
    ) -> list[Finding]:
        guard = self.guard
        if guard is None or not guard.exists:
            path = guard.path if guard is not None else "tests/test_manual_dev_merge.py"
            return [
                Finding(
                    "W-NO-GUARD",
                    "-",
                    f"guard test not found: {path}",
                    severity="error" if require_guard else "",
                )
            ]
        if policies is None:
            return []
        findings: list[Finding] = []
        guard_ids = guard.literal_ids(ID_GUARD_TEST)
        manifest_ids = set(policies)
        if guard_ids is None:
            findings.append(
                Finding("E-GUARD-ID", "-", f"cannot parse id set from {ID_GUARD_TEST}")
            )
        elif guard_ids != manifest_ids:
            findings.append(
                Finding(
                    "E-GUARD-ID",
                    "-",
                    "guard ids != manifest ids: "
                    f"missing-from-guard={sorted(manifest_ids - guard_ids)}, "
                    f"extra-in-guard={sorted(guard_ids - manifest_ids)}",
                )
            )
        guard_enabled = guard.literal_ids(ENABLED_GUARD_TEST)
        manifest_enabled = {cid for cid, policy in policies.items() if policy.enabled}
        if guard_enabled is None:
            findings.append(
                Finding(
                    "E-GUARD-ENABLED",
                    "-",
                    f"cannot parse enabled set from {ENABLED_GUARD_TEST}",
                )
            )
        elif guard_enabled != manifest_enabled:
            findings.append(
                Finding(
                    "E-GUARD-ENABLED",
                    "-",
                    "guard enabled-set != manifest enabled-set: "
                    f"missing-from-guard={sorted(manifest_enabled - guard_enabled)}, "
                    f"extra-in-guard={sorted(guard_enabled - manifest_enabled)}",
                )
            )
        return findings

    def _live_findings(
        self,
        policies: dict[str, ChannelPolicy],
        *,
        all_records: bool,
        repos: Sequence[str],
        prs: Sequence[int],
    ) -> list[Finding]:
        if self.api is None:
            raise ChannelGenError("live check требует GitHub API (или --offline)")
        findings: list[Finding] = []
        for channel_id, policy in sorted(policies.items()):
            if repos and policy.repository not in repos:
                continue
            if prs and policy.pr not in prs:
                continue
            marker = self.manifest.marker(channel_id)
            if not policy.enabled:
                # --all: disabled audit-записи не проверяются на drift; единственный
                # интересный сигнал — backlog-маркер на merged PR.
                if not all_records or marker is None:
                    continue
                try:
                    pr = get_pull(self.api, policy.repository, policy.pr)
                except GitHubError as exc:
                    if exc.status == 404:
                        continue
                    raise
                if pr.get("merged_at") and parse_backlog_marker(marker) is not None:
                    findings.append(
                        Finding(
                            "W-BACKLOG",
                            channel_id,
                            f"enabled-on-merged marker on disabled record: {marker}",
                        )
                    )
                continue

            try:
                pr = get_pull(self.api, policy.repository, policy.pr)
            except GitHubError as exc:
                if exc.status == 404:
                    findings.append(
                        Finding(
                            "E-PR-MISSING",
                            channel_id,
                            f"PR {policy.repository}#{policy.pr} not found (404)",
                        )
                    )
                    continue
                raise

            merged_at = pr.get("merged_at")
            state = str(pr.get("state") or "")
            if merged_at:
                parsed_marker = parse_backlog_marker(marker)
                if marker is None:
                    findings.append(
                        Finding(
                            "E-ENABLED-MERGED",
                            channel_id,
                            f"PR {policy.repository}#{policy.pr} merged "
                            f"{merged_at}; disable or add backlog marker",
                        )
                    )
                elif parsed_marker is not None:
                    reason, owner, since = parsed_marker
                    findings.append(
                        Finding(
                            "W-BACKLOG",
                            channel_id,
                            f"enabled-on-merged marker: {reason}; "
                            f"owner {owner}; since {since}",
                        )
                    )
                # Malformed marker: E-BACKLOG-MARKER уже из статической проверки.
            elif state == "closed":
                findings.append(
                    Finding(
                        "E-ENABLED-CLOSED",
                        channel_id,
                        f"PR {policy.repository}#{policy.pr} closed without "
                        "merge; disable",
                    )
                )

            head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
            base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
            live_head_ref = str(head.get("ref") or "")
            live_base_ref = str(base.get("ref") or "")
            head_sha = str(head.get("sha") or "")
            if live_head_ref != policy.head_ref:
                findings.append(
                    Finding(
                        "E-HEAD-REF",
                        channel_id,
                        f"live head.ref={live_head_ref!r} != channel "
                        f"head_ref={policy.head_ref!r}",
                    )
                )
            if live_base_ref != policy.base_ref:
                findings.append(
                    Finding(
                        "E-BASE-REF",
                        channel_id,
                        f"live base.ref={live_base_ref!r} != channel "
                        f"base_ref={policy.base_ref!r}",
                    )
                )

            if policy.allowed_paths is None:
                findings.append(
                    Finding(
                        "W-NULL-PATHS",
                        channel_id,
                        "allowed_paths: null (legacy; exact-set is not enforced)",
                    )
                )
            elif head_sha:
                actual = set(list_pull_files(self.api, policy.repository, policy.pr))
                expected = set(policy.allowed_paths)
                if actual != expected:
                    findings.append(
                        Finding(
                            "E-FILES-DRIFT",
                            channel_id,
                            "allowed_paths != Files API: "
                            f"missing {sorted(expected - actual)}, "
                            f"extra {sorted(actual - expected)}",
                        )
                    )

            if head_sha:
                checks = latest_checks(
                    list_check_runs(self.api, policy.repository, head_sha)
                )
                for name in policy.native_checks:
                    run = checks.get(name)
                    if run is None:
                        findings.append(
                            Finding(
                                "E-NATIVE-MISSING",
                                channel_id,
                                f"native check {name!r} not found on head "
                                f"{head_sha[:12]}",
                            )
                        )
                        continue
                    status = check_status(run)
                    if status != "success":
                        findings.append(
                            Finding(
                                "E-NATIVE-FAIL",
                                channel_id,
                                f"native check {name!r} is {status} on head "
                                f"{head_sha[:12]}",
                            )
                        )

            verified = self.manifest.verified_head(channel_id)
            if verified and head_sha and not head_sha.startswith(verified):
                findings.append(
                    Finding(
                        "W-HEAD-SHA",
                        channel_id,
                        f"audit comment head {verified} != live {head_sha[:12]}",
                    )
                )

            mergeable = pr.get("mergeable")
            mergeable_state = str(pr.get("mergeable_state") or "")
            if state == "open":
                if mergeable is not True or mergeable_state in BLOCKED_MERGEABLE_STATES:
                    findings.append(
                        Finding(
                            "W-MERGEABLE",
                            channel_id,
                            f"mergeable={mergeable!r} "
                            f"mergeable_state={mergeable_state or 'unknown'}",
                        )
                    )
                elif mergeable_state == "blocked":
                    findings.append(
                        Finding(
                            "W-BLOCKED",
                            channel_id,
                            "mergeable_state=blocked (allowed only on initial "
                            "snapshot)",
                        )
                    )
        return findings

    # -------------------------------------------------------------- add/self
    def _fresh(self) -> "ChannelGen":
        """Генератор с новым ApiCache: повторные live-GET без мемоизации."""
        if self.api is None:
            raise ChannelGenError("live re-GET требует GitHub API")
        return ChannelGen(
            ApiCache(self.api.gh),
            self.manifest,
            self.guard,
            native_override=self.native_override,
            channel_id_override=self.channel_id_override,
        )

    def _reload_local(self) -> None:
        """Перечитать манифест/guard с диска: мутирующая команда обязана
        видеть состояние после предыдущих записей (идемпотентность I9)."""
        self.manifest = PolicyManifest(self.manifest.path)
        if self.guard is not None:
            self.guard = GuardTest(self.guard.path)

    def _require_guard(self) -> GuardTest:
        guard = self.guard
        if guard is None or not guard.exists:
            path = guard.path if guard is not None else DEFAULT_GUARD_TEST
            raise ChannelGenError(
                f"guard-тест не найден: {path}; add/self обязаны обновлять "
                "guard-множества (I10)"
            )
        return guard

    def _add_existing_action(
        self, channel_id: str, raw: dict[str, Any], candidate: Candidate
    ) -> tuple[str, str, list[str]]:
        """Статус существующей записи для add: noop | refused (+ детали)."""
        repo, number = candidate.repo, candidate.pr
        owner = (raw.get("repository"), raw.get("pr"))
        if owner != (repo, number):
            # --channel-id может указать на запись чужого PR; молчаливый noop
            # выдал бы «канал уже есть» за успех для нового PR (§3.3 п.2).
            return (
                "refused",
                f"channel id {channel_id!r} is already used by "
                f"{owner[0]}#{owner[1]}, not by {repo}#{number}; uniqueness of "
                "the id across the manifest is required (manual decision)",
                [],
            )
        if raw.get("enabled") is not True:
            return (
                "refused",
                "channel exists as disabled audit record; re-enabling is a "
                "policy decision (manual edit or policy-PR)",
                [],
            )
        if raw.get("head_ref") != candidate.head_ref:
            return (
                "refused",
                f"head_ref drift: manifest {raw.get('head_ref')!r} != live "
                f"{candidate.head_ref!r}; manual decision required "
                "(branch rename or new channel), not a silent rewrite",
                [],
            )
        recorded = raw.get("allowed_paths")
        if recorded is None or list(recorded) != list(candidate.allowed_paths):
            return (
                "refused",
                "allowed_paths drift: manifest "
                f"{sorted(recorded) if isinstance(recorded, list) else recorded!r} "
                f"!= Files API {sorted(candidate.allowed_paths)}; refusing to "
                "overwrite silently",
                [],
            )
        notes: list[str] = []
        verified = self.manifest.verified_head(channel_id)
        if verified and candidate.head_sha and not candidate.head_sha.startswith(verified):
            notes.append(
                f"{channel_id}: live head advanced; audit comment is stale "
                "(W-HEAD-SHA on check), record stays untouched"
            )
        return ("noop", "identical enabled record (idempotent)", notes)

    def _apply_mutation(
        self,
        *,
        manifest_text: str,
        guard_text: str,
        expected_enabled: dict[str, bool],
        blocks_delta: int,
        label: str,
        replaced_comments: Sequence[str] | None = None,
        inserted_comments: Sequence[str] = (),
    ) -> None:
        """Атомарная запись + post-write validation + авто-revert (§6.4).

        ``replaced_comments``/``inserted_comments`` описывают осознанную замену
        аудит-комментария (self-запись: старый 3-строчный аудит → новый
        2-строчный).  Тогда вместо «число комментариев не уменьшилось»
        проверяется точный мультимножественный состав: до-состояние минус
        заменённые строки плюс вставленные.  Любая другая потеря или добавка
        комментария остаётся ошибкой с откатом.
        """
        manifest_path = self.manifest.path
        guard_path = self.guard.path if self.guard is not None else DEFAULT_GUARD_TEST
        targets: list[tuple[Path, str]] = [(manifest_path, manifest_text)]
        if guard_text != (self.guard.text if self.guard else ""):
            targets.append((guard_path, guard_text))
        dirty = git_dirty_lines([path for path, _ in targets])
        if dirty:
            raise ChannelGenError(
                "рабочее дерево содержит чужие правки целевых файлов "
                f"({len(dirty)}); запись отменена"
            )
        try:
            before_manifest = _read_bounded_text(manifest_path)
            before_guard = _read_bounded_text(guard_path)
            backups = [
                (path, _read_bounded_bytes(path)) for path, _ in targets
            ]
        except (OSError, UnicodeDecodeError) as exc:
            raise ChannelGenError(
                f"{label}: cannot read write targets: {exc}"
            ) from exc
        try:
            for path, text in targets:
                tmp = path.with_name(path.name + ".channel-gen.tmp")
                tmp.write_text(text, encoding="utf-8")
                os.replace(tmp, path)

            def _validate() -> None:
                after = PolicyManifest(manifest_path)
                policies = after.policies()  # strict load_policy
                for channel_id, enabled in expected_enabled.items():
                    policy = policies.get(channel_id)
                    if policy is None:
                        raise ChannelGenError(
                            f"post-write validation: channel {channel_id!r} missing"
                        )
                    if policy.enabled != enabled:
                        raise ChannelGenError(
                            f"post-write validation: {channel_id!r} "
                            f"enabled={policy.enabled}, expected {enabled}"
                        )
                guard_after = GuardTest(guard_path)
                id_set = guard_after.literal_ids(ID_GUARD_TEST)
                enabled_set = guard_after.literal_ids(ENABLED_GUARD_TEST)
                if id_set is None or enabled_set is None:
                    raise ChannelGenError(
                        "post-write validation: cannot re-parse guard sets"
                    )
                # Literal-скан видит и склеенные литералы ("a" "b"), поэтому
                # отдельность элементов проверяется AST-парсером.
                id_elements = guard_after.element_ids(ID_GUARD_TEST)
                if id_elements is None:
                    raise ChannelGenError(
                        "post-write validation: guard id set is not a "
                        "parseable set of string constants (implicit "
                        "concatenation?)"
                    )
                for channel_id, enabled in expected_enabled.items():
                    if channel_id not in id_set or channel_id not in id_elements:
                        raise ChannelGenError(
                            f"post-write validation: {channel_id!r} is not a "
                            "separate element of guard id set (implicit "
                            "string concatenation?)"
                        )
                    if (channel_id in enabled_set) != enabled:
                        raise ChannelGenError(
                            f"post-write validation: {channel_id!r} "
                            f"enabled-set membership {channel_id in enabled_set} "
                            f"!= expected {enabled}"
                        )
                    if enabled:
                        enabled_elements = guard_after.element_ids(
                            ENABLED_GUARD_TEST
                        )
                        if (
                            enabled_elements is None
                            or channel_id not in enabled_elements
                        ):
                            raise ChannelGenError(
                                f"post-write validation: {channel_id!r} is not "
                                "a separate element of guard enabled set "
                                "(implicit string concatenation?)"
                            )
                # Точечные assert'ы enabled: после пересчёта они обязаны
                # совпадать с ожидаемым состоянием канала, иначе native CI
                # упадёт уже после merge policy-PR.
                assert_states = guard_assert_states(guard_after.text or "")
                for channel_id, enabled in expected_enabled.items():
                    states = assert_states.get(channel_id)
                    if states is not None and states != {enabled}:
                        raise ChannelGenError(
                            f"post-write validation: {channel_id!r} point "
                            f"assert(s) {sorted(states)} != expected "
                            f"enabled={enabled}"
                        )
                if len(after.blocks) != len(self.manifest.blocks) + blocks_delta:
                    raise ChannelGenError(
                        "post-write validation: unexpected channel block count "
                        f"({len(after.blocks)} != {len(self.manifest.blocks)} + {blocks_delta})"
                    )
                if replaced_comments is None:
                    if comment_line_count(after.text) < comment_line_count(
                        before_manifest
                    ):
                        raise ChannelGenError(
                            "post-write validation: manifest comment count decreased"
                        )
                else:
                    before_comments = Counter(comment_lines(before_manifest))
                    replaced = Counter(replaced_comments)
                    if replaced - before_comments:
                        raise ChannelGenError(
                            "post-write validation: replaced audit lines are not "
                            "present in the manifest before write"
                        )
                    expected = before_comments - replaced
                    expected.update(inserted_comments)
                    expected = +expected
                    if Counter(comment_lines(after.text)) != expected:
                        raise ChannelGenError(
                            "post-write validation: manifest comments changed "
                            "beyond the replaced audit run"
                        )
                if comment_line_count(guard_after.text or "") < comment_line_count(
                    before_guard
                ):
                    raise ChannelGenError(
                        "post-write validation: guard comment count decreased"
                    )
                check_added_whitespace(before_manifest, after.text, "manifest")
                check_added_whitespace(
                    before_guard, guard_after.text or "", "guard"
                )
                # Счётчики guard обязаны совпадать с манифестом (stale
                # число = падение native CI после merge policy-PR).
                strict_count = len(policies)
                strict_enabled = sum(
                    1 for policy in policies.values() if policy.enabled
                )
                for match in LEN_POLICIES_ASSERT_RE.finditer(guard_after.text or ""):
                    if int(match.group(2)) != strict_count:
                        raise ChannelGenError(
                            "post-write validation: len(POLICIES) assert "
                            f"{match.group(2)} != manifest channels {strict_count}"
                        )
                for match in ENABLED_SUM_ASSERT_RE.finditer(guard_after.text or ""):
                    if int(match.group(2)) != strict_enabled:
                        raise ChannelGenError(
                            "post-write validation: enabled-sum assert "
                            f"{match.group(2)} != manifest enabled {strict_enabled}"
                        )
                try:
                    compile(guard_after.text or "", str(guard_path), "exec")
                except SyntaxError as exc:
                    raise ChannelGenError(
                        f"post-write validation: guard does not compile: {exc}"
                    ) from exc

            _validate()
        except Exception as exc:
            for (path, _), (backup_path, data) in zip(targets, backups):
                try:
                    tmp = backup_path.with_name(backup_path.name + ".channel-gen.revert")
                    tmp.write_bytes(data)
                    os.replace(tmp, path)
                except OSError:  # pragma: no cover - revert сам не должен падать
                    pass
            raise ChannelGenError(
                f"{label}: write failed, files reverted from backup: {exc}"
            ) from exc

    def add(
        self,
        repo: str,
        prs: Sequence[int],
        *,
        write: bool = False,
        allow_reused_head_ref: bool = False,
        issue: int | None = None,
        issue_repo: str | None = None,
        superseded_id: str | None = None,
    ) -> MutateOutcome:
        """§3.3: live-блок канала + оба guard-множества, батч all-or-nothing.

        ``superseded_id`` -- явный id нового канала для PR, у которого уже
        есть enabled-канал с ДРУГИМ ``allowed_paths`` (дрейф file-set).
        Старая запись не переписывается (I6; merger exact-match), новый
        канал получает суффикс-id (``<slug>-<pr>b``, прецедент
        ``fah-core-366b``) и точные live-пути.  Без ``superseded_id``
        прежний контракт отказа по drift сохраняется.
        """
        if self.api is None:
            raise ChannelGenError("add требует live GitHub API")
        if not prs:
            raise ChannelGenError("add требует хотя бы один --pr")
        self._reload_local()
        guard = self._require_guard()
        native_checks = self.native_for(repo)
        by_pr, by_head, by_id = self._manifest_index()
        # Снимок до батча: _preflight_toc классифицирует по манифесту на диске
        # (индекс мутируется по ходу батча, см. ниже).
        initial_index = (
            dict(by_pr),
            {key: list(value) for key, value in by_head.items()},
            dict(by_id),
        )
        lenient = self.manifest.lenient_channels()
        actions: list[MutateAction] = []
        notes: list[str] = []
        refused = False
        fresh_blocks: list[tuple[str, Candidate]] = []
        fresh_ids: set[str] = set()
        superseded_of: dict[str, str] = {}
        unique_prs = list(dict.fromkeys(prs))
        explicit_superseded = (
            superseded_id
            if superseded_id and len(unique_prs) == 1
            else None
        )
        if explicit_superseded and not _valid_channel_id(explicit_superseded):
            raise ChannelGenError(
                f"небезопасный superseded channel id {explicit_superseded!r}"
            )
        for number in unique_prs:  # повтор --pr N не даёт N блоков
            pr_data = get_pull(self.api, repo, number)
            candidate = self._classify(
                repo, pr_data, native_checks, by_pr, by_head, by_id
            )
            existing_super = (
                lenient.get(explicit_superseded) if explicit_superseded else None
            )
            if existing_super is not None:
                # Идемпотентность повторного superseded-add: идентичная
                # запись -> noop, drift/чужой владелец -> отказ.
                action, detail, extra = self._add_existing_action(
                    explicit_superseded, existing_super, candidate
                )
                actions.append(
                    MutateAction(action, explicit_superseded, repo, number, detail)
                )
                notes.extend(extra)
                if action == "refused":
                    refused = True
                continue
            drifted = ""
            if explicit_superseded:
                # Superseded-путь (явный id от merge-train proposal или
                # auto-channel apply): PR с дрейфовавшим enabled-каналом.
                drifted = drifted_enabled_channel(candidate, lenient)
            if drifted:
                try:
                    channel_id = channel_id_for(
                        repo,
                        number,
                        existing=by_id,
                        override=explicit_superseded,
                    )
                except ChannelGenError as exc:
                    refused = True
                    actions.append(
                        MutateAction(
                            "refused", explicit_superseded, repo, number, str(exc)
                        )
                    )
                    continue
                covered = live_paths_covered_by(candidate, lenient, exclude=drifted)
                if covered:
                    refused = True
                    actions.append(
                        MutateAction(
                            "refused",
                            channel_id,
                            repo,
                            number,
                            f"live allowed_paths already covered by channel "
                            f"{covered!r}; superseded channel not needed",
                        )
                    )
                    continue
                if candidate.gate_verdict != "candidate":
                    refused = True
                    actions.append(
                        MutateAction(
                            "refused",
                            channel_id,
                            repo,
                            number,
                            f"verdict={candidate.gate_verdict}; superseded "
                            f"channel for drifted {drifted!r} needs merge-ready PR",
                        )
                    )
                    continue
                superseded_of[channel_id] = drifted
                notes.append(
                    f"{channel_id}: superseded channel for drifted {drifted!r} "
                    "(allowed_paths differ; merger exact-matches live file set)"
                )
            else:
                if explicit_superseded:
                    # Superseded-id передан, но дрейфа больше нет (PR вернул
                    # прежний file-set/запись уже покрывает live-пути):
                    # молча добавлять второй канал с тем же набором нельзя
                    # (E-DUP-PR/HEAD), поэтому явный отказ.
                    covered = live_paths_covered_by(candidate, lenient)
                    refused = True
                    actions.append(
                        MutateAction(
                            "refused",
                            explicit_superseded,
                            repo,
                            number,
                            "no allowed_paths drift for superseded channel "
                            f"{explicit_superseded!r}"
                            + (
                                f": live paths already covered by {covered!r}"
                                if covered
                                else ""
                            ),
                        )
                    )
                    continue
                try:
                    channel_id = channel_id_for(
                        repo,
                        number,
                        existing=by_id,
                        override=self.channel_id_override,
                    )
                except ChannelGenError as exc:
                    refused = True
                    actions.append(
                        MutateAction("refused", f"{channel_slug(repo)}-{number}", repo, number, str(exc))
                    )
                    continue
                other = by_pr.get((repo, number))
                if other is not None and other != channel_id:
                    refused = True
                    actions.append(
                        MutateAction(
                            "refused",
                            channel_id,
                            repo,
                            number,
                            f"channel {other!r} already covers {repo}#{number}",
                        )
                    )
                    continue
            existing_raw = lenient.get(channel_id)
            if existing_raw is not None:
                # Идемпотентность/drift существующей записи важнее вердикта
                # scan (existing-PR с тем же head/paths = no-op, без rewrite).
                action, detail, extra = self._add_existing_action(
                    channel_id, existing_raw, candidate
                )
                actions.append(MutateAction(action, channel_id, repo, number, detail))
                notes.extend(extra)
                if action == "refused":
                    refused = True
                continue
            holders = [
                channel
                for channel in by_head.get((repo, candidate.head_ref), [])
                if by_id.get(channel, (repo, -1))[1] != number
            ]
            enabled_holders = [
                channel
                for channel in holders
                if lenient.get(channel, {}).get("enabled") is True
                or channel in fresh_ids
            ]
            reused_ok = bool(allow_reused_head_ref and holders and not enabled_holders)
            verdict = candidate.gate_verdict if drifted else candidate.verdict
            if verdict == "duplicate-head" and reused_ok:
                # --allow-reused-head-ref: head_ref занят только disabled
                # audit-записями; осознанное исключение из duplicate-head.
                candidate = replace(candidate, verdict="candidate", detail="")
                verdict = "candidate"
            if verdict != "candidate":
                refused = True
                detail = (
                    f"verdict={candidate.verdict} ({candidate.detail})"
                    if drifted
                    else f"verdict={verdict} ({candidate.detail})"
                )
                if verdict == "duplicate-head" and holders:
                    detail += (
                        "; pass --allow-reused-head-ref only for disabled "
                        "audit records"
                    )
                actions.append(
                    MutateAction("refused", channel_id, repo, number, detail)
                )
                continue
            if not candidate.allowed_paths:
                refused = True
                actions.append(
                    MutateAction(
                        "refused",
                        channel_id,
                        repo,
                        number,
                        "Files API returned no files: allowed_paths would be "
                        "empty/null (unrestricted); refusing (fail-closed)",
                    )
                )
                continue
            if holders and not reused_ok:
                refused = True
                actions.append(
                    MutateAction(
                        "refused",
                        channel_id,
                        repo,
                        number,
                        f"head_ref {candidate.head_ref!r} already used by "
                        f"{', '.join(sorted(holders))}"
                        + (" (enabled record)" if enabled_holders else "")
                        + "; pass --allow-reused-head-ref only for disabled "
                        "audit records",
                    )
                )
                continue
            fresh_blocks.append((channel_id, candidate))
            fresh_ids.add(channel_id)
            # Индекс обновляется сразу: следующий PR батча видит этот блок,
            # поэтому E-DUP-PR/HEAD не проскакивают в итоговый манифест.
            by_pr[(repo, number)] = channel_id
            by_head.setdefault((repo, candidate.head_ref), []).append(channel_id)
            by_id[channel_id] = (repo, number)
            actions.append(MutateAction("append", channel_id, repo, number, ""))
        if refused:
            return MutateOutcome(actions=actions, changed=False, refused=True)
        if not fresh_blocks:
            return MutateOutcome(
                actions=actions, changed=False, refused=False, notes=notes
            )
        manifest_text = self.manifest.with_appended_blocks(
            [
                render_channel_block(
                    channel_id=channel_id,
                    enabled=True,
                    repository=repo,
                    base_ref="main",
                    head_ref=candidate.head_ref,
                    pr=candidate.pr,
                    native_checks=candidate.native_checks,
                    allowed_paths=candidate.allowed_paths,
                    comment_lines=audit_comment_lines(
                        head_sha=candidate.head_sha,
                        native_checks=candidate.native_checks,
                        native=candidate.native,
                        mergeable_state=candidate.mergeable_state,
                        repo=repo,
                        pr=candidate.pr,
                    ),
                    issue=issue,
                    issue_repo=issue_repo,
                )
                for channel_id, candidate in fresh_blocks
            ]
        )
        self._assert_fresh_blocks_unique(manifest_text, fresh_blocks)
        guard_text = guard.text or ""
        for channel_id, _ in fresh_blocks:
            guard_text = guard_add_id(guard_text, ID_GUARD_TEST, channel_id)
            guard_text = guard_add_id(guard_text, ENABLED_GUARD_TEST, channel_id)
            guard_text = guard_set_assert(guard_text, channel_id, True)
        guard_text = guard_bump_counts(
            guard_text, len(fresh_blocks), len(fresh_blocks)
        )
        manifest_diff = unified_diff_text(
            self.manifest.text, manifest_text, self.manifest.path.name
        )
        guard_diff = (
            unified_diff_text(guard.text or "", guard_text, guard.path.name)
            if guard_text != (guard.text or "")
            else ""
        )
        if write:
            self._preflight_toc(
                repo,
                fresh_blocks,
                native_checks,
                *initial_index,
                allow_reused_head_ref=allow_reused_head_ref,
                superseded_of=superseded_of,
            )
            self._apply_mutation(
                manifest_text=manifest_text,
                guard_text=guard_text,
                expected_enabled={channel_id: True for channel_id, _ in fresh_blocks},
                blocks_delta=len(fresh_blocks),
                label="add",
            )
        return MutateOutcome(
            actions=actions,
            changed=True,
            refused=False,
            manifest_diff=manifest_diff,
            guard_diff=guard_diff,
            notes=notes,
            manifest_text=manifest_text,
            guard_text=guard_text,
        )

    def _assert_fresh_blocks_unique(
        self, manifest_text: str, fresh_blocks: Sequence[tuple[str, Candidate]]
    ) -> None:
        """Финальный fail-closed: fresh-блоки не дублируют id/repo+PR/head_ref.

        Проверка идёт по итоговому тексту манифеста (E-DUP-ID/PR/HEAD из
        ``duplicate_findings``), а не только по индексу до батча.  Совпадение
        fresh-канала с уже существующей disabled audit-записью по head_ref
        легально только как явный ``--allow-reused-head-ref`` (там в группе
        один fresh id) и здесь не блокируется.
        """
        final = PolicyManifest.from_text(manifest_text, self.manifest.path)
        final_lenient = final.lenient_channels()
        raw_counts = Counter(final.raw_ids())
        by_pr: dict[tuple[str, int], list[str]] = {}
        by_head: dict[tuple[str, str], list[str]] = {}
        for channel_id, raw in final_lenient.items():
            repo = raw.get("repository")
            number = raw.get("pr")
            head_ref = raw.get("head_ref")
            if not isinstance(repo, str):
                continue
            if isinstance(number, int) and not isinstance(number, bool):
                by_pr.setdefault((repo, number), []).append(channel_id)
            if isinstance(head_ref, str) and head_ref:
                by_head.setdefault((repo, head_ref), []).append(channel_id)
        fresh_ids = {channel_id for channel_id, _ in fresh_blocks}
        problems: list[str] = []
        for channel_id, candidate in fresh_blocks:
            if raw_counts[channel_id] > 1:
                problems.append(
                    f"E-DUP-ID {channel_id} repeated {raw_counts[channel_id]} times"
                )
            pr_group = by_pr.get((candidate.repo, candidate.pr), [])
            head_group = by_head.get((candidate.repo, candidate.head_ref), [])
            for code, group in (("E-DUP-PR", pr_group), ("E-DUP-HEAD", head_group)):
                if len(group) > 1 and len(set(group) & fresh_ids) > 1:
                    problems.append(
                        f"{code} {channel_id}: {', '.join(sorted(group))}"
                    )
        if problems:
            raise ChannelGenError(
                "итоговый манифест содержал бы дубликаты каналов: "
                + "; ".join(problems)
            )

    def _preflight_toc(
        self,
        repo: str,
        blocks: Sequence[tuple[str, Candidate]],
        native_checks: Sequence[str],
        by_pr: dict[tuple[str, int], str],
        by_head: dict[tuple[str, str], list[str]],
        by_id: dict[str, tuple[str, int]],
        *,
        allow_reused_head_ref: bool = False,
        superseded_of: dict[str, str] | None = None,
    ) -> None:
        """Повторный live-GET перед записью: drift → отказ (TOCTOU, §3.1)."""
        fresh = self._fresh()
        lenient = fresh.manifest.lenient_channels()
        superseded_of = superseded_of or {}
        for channel_id, candidate in blocks:
            pr_data = get_pull(fresh.api, repo, candidate.pr)
            again = fresh._classify(repo, pr_data, native_checks, by_pr, by_head, by_id)
            verdict = again.verdict
            if channel_id in superseded_of:
                # Superseded-запись: классификация по-прежнему видит старый
                # дрейфовавший канал (verdict=existing), а нам нужен live
                # gate_verdict PR'а и отсутствие покрытия live-набора.
                drifted = drifted_enabled_channel(again, lenient)
                if not drifted or live_paths_covered_by(
                    again, lenient, exclude=drifted
                ):
                    raise ChannelGenError(
                        f"TOCTOU: {repo}#{candidate.pr} superseded channel "
                        "no longer needed before write; nothing written"
                    )
                verdict = again.gate_verdict
            if verdict == "duplicate-head" and allow_reused_head_ref:
                holders = [
                    channel
                    for channel in by_head.get((repo, again.head_ref), [])
                    if by_id.get(channel, (repo, -1))[1] != again.pr
                ]
                if holders and all(
                    lenient.get(channel, {}).get("enabled") is not True
                    for channel in holders
                ):
                    verdict = "candidate"
            if verdict != "candidate":
                raise ChannelGenError(
                    f"TOCTOU: {repo}#{candidate.pr} verdict changed to "
                    f"{again.verdict} before write; nothing written"
                )
            field = candidate_drift(candidate, again)
            if field:
                raise ChannelGenError(
                    f"TOCTOU: {repo}#{candidate.pr} {field} changed during run; "
                    "nothing written (re-run add on the fresh state)"
                )

    def self_channel(
        self,
        pr: int,
        *,
        branch: str | None = None,
        update_branch: bool = False,
        write: bool = False,
    ) -> MutateOutcome:
        """§3.5: self-канал policy-PR fah-manage-settings-<pr> (генератор не диспатчит)."""
        if self.api is None:
            raise ChannelGenError("self требует live GitHub API")
        self._reload_local()
        guard = self._require_guard()
        repo = SELF_REPO
        native_checks = self.native_for(repo)
        channel_id = f"fah-manage-settings-{pr}"
        pr_data = get_pull(self.api, repo, pr)
        state = str(pr_data.get("state") or "")
        head = pr_data.get("head") if isinstance(pr_data.get("head"), dict) else {}
        base = pr_data.get("base") if isinstance(pr_data.get("base"), dict) else {}
        live_head_ref = str(head.get("ref") or "")
        live_head_sha = str(head.get("sha") or "")
        live_base_ref = str(base.get("ref") or "")
        if branch is not None and branch != live_head_ref:
            return MutateOutcome(
                actions=[
                    MutateAction(
                        "refused",
                        channel_id,
                        repo,
                        pr,
                        f"live head.ref={live_head_ref!r} != --branch {branch!r}",
                    )
                ],
                changed=False,
                refused=True,
            )
        if state != "open":
            return MutateOutcome(
                actions=[
                    MutateAction(
                        "refused",
                        channel_id,
                        repo,
                        pr,
                        f"PR state={state or 'missing'}; self is for open policy-PRs",
                    )
                ],
                changed=False,
                refused=True,
            )
        if live_base_ref != "main":
            return MutateOutcome(
                actions=[
                    MutateAction(
                        "refused",
                        channel_id,
                        repo,
                        pr,
                        f"base={live_base_ref!r}; self is for base main "
                        "(stacked PR needs retarget first)",
                    )
                ],
                changed=False,
                refused=True,
            )
        files = list_pull_files(self.api, repo, pr)
        if files != list(POLICY_PR_PATHS):
            return MutateOutcome(
                actions=[
                    MutateAction(
                        "refused",
                        channel_id,
                        repo,
                        pr,
                        "Files API != exactly the two policy files "
                        f"{sorted(POLICY_PR_PATHS)}: got {files}; not a pure "
                        "policy-PR (merger-code channels are handled manually, "
                        "CHANNEL_AUTOGEN_SPEC §8.4)",
                    )
                ],
                changed=False,
                refused=True,
            )
        lenient = self.manifest.lenient_channels()
        existing_raw = lenient.get(channel_id)
        notes: list[str] = []
        update_head_ref = False
        # Дубликаты по ВСЕМ каналам, не только по совпадению id: второй канал
        # на тот же repo+PR или head_ref ломает манифест (E-DUP-PR/HEAD).
        other_pr = [
            other
            for other, raw in lenient.items()
            if other != channel_id
            and raw.get("repository") == repo
            and isinstance(raw.get("pr"), int)
            and not isinstance(raw.get("pr"), bool)
            and raw.get("pr") == pr
        ]
        if other_pr:
            return MutateOutcome(
                actions=[
                    MutateAction(
                        "refused",
                        channel_id,
                        repo,
                        pr,
                        f"channel(s) {', '.join(sorted(other_pr))} already "
                        f"cover {repo}#{pr}",
                    )
                ],
                changed=False,
                refused=True,
            )
        other_head = [
            other
            for other, raw in lenient.items()
            if other != channel_id
            and raw.get("repository") == repo
            and raw.get("head_ref") == live_head_ref
        ]
        if other_head:
            return MutateOutcome(
                actions=[
                    MutateAction(
                        "refused",
                        channel_id,
                        repo,
                        pr,
                        f"head_ref {live_head_ref!r} already used by "
                        f"{', '.join(sorted(other_head))}",
                    )
                ],
                changed=False,
                refused=True,
            )
        if existing_raw is not None:
            if (
                existing_raw.get("repository") != repo
                or existing_raw.get("pr") != pr
            ):
                return MutateOutcome(
                    actions=[
                        MutateAction(
                            "refused",
                            channel_id,
                            repo,
                            pr,
                            "channel id already used by another "
                            f"(repository, pr) record: {existing_raw.get('repository')}"
                            f"#{existing_raw.get('pr')}",
                        )
                    ],
                    changed=False,
                    refused=True,
                )
            recorded_head_ref = existing_raw.get("head_ref")
            recorded_paths = existing_raw.get("allowed_paths")
            if recorded_head_ref != live_head_ref:
                if not update_branch:
                    return MutateOutcome(
                        actions=[
                            MutateAction(
                                "refused",
                                channel_id,
                                repo,
                                pr,
                                f"head_ref drift: manifest {recorded_head_ref!r} "
                                f"!= live {live_head_ref!r}; the channel is bound "
                                "to the PR branch, pass --update-branch for an "
                                "explicit rebind",
                            )
                        ],
                        changed=False,
                        refused=True,
                    )
                update_head_ref = True
            if recorded_paths is None or list(recorded_paths) != list(
                POLICY_PR_PATHS
            ):
                recorded = (
                    "null" if recorded_paths is None else sorted(recorded_paths)
                )
                return MutateOutcome(
                    actions=[
                        MutateAction(
                            "refused",
                            channel_id,
                            repo,
                            pr,
                            "allowed_paths drift: manifest "
                            f"{recorded} != {sorted(POLICY_PR_PATHS)}",
                        )
                    ],
                    changed=False,
                    refused=True,
                )
            if existing_raw.get("enabled") is not True:
                return MutateOutcome(
                    actions=[
                        MutateAction(
                            "refused",
                            channel_id,
                            repo,
                            pr,
                            "channel exists as disabled audit record; "
                            "re-enabling is a policy decision",
                        )
                    ],
                    changed=False,
                    refused=True,
                )
        comment_lines = self_audit_comment_lines(pr=pr, branch=live_head_ref)
        expected_enabled = {channel_id: True}
        blocks_delta = 0
        replaced_audit: list[str] | None = None
        if existing_raw is not None:
            # Старый аудит (например, 3-строчный Verified head) осознанно
            # заменяется более коротким: guard разрешает ровно эту замену.
            replaced_audit = self.manifest.audit_run_lines(channel_id) or []
            manifest_text = self.manifest.with_verified_comment(
                channel_id, comment_lines
            )
            if update_head_ref:
                # Сначала комментарий, затем rebinding ветки: правки на
                # промежуточном тексте, соседние блоки не затрагиваются.
                stepped = PolicyManifest.from_text(manifest_text, self.manifest.path)
                manifest_text = stepped.with_head_ref(channel_id, live_head_ref)
            action = "update-comment"
        else:
            block = render_channel_block(
                channel_id=channel_id,
                enabled=True,
                repository=repo,
                base_ref="main",
                head_ref=live_head_ref,
                pr=pr,
                native_checks=native_checks,
                allowed_paths=list(POLICY_PR_PATHS),
                comment_lines=comment_lines,
            )
            manifest_text = self.manifest.with_appended_block(block)
            blocks_delta = 1
            action = "append"
        guard_text = guard.text or ""
        guard_text = guard_add_id(guard_text, ID_GUARD_TEST, channel_id)
        guard_text = guard_add_id(guard_text, ENABLED_GUARD_TEST, channel_id)
        guard_text = guard_set_assert(guard_text, channel_id, True)
        guard_text = guard_bump_counts(guard_text, blocks_delta, blocks_delta)
        manifest_diff = unified_diff_text(
            self.manifest.text, manifest_text, self.manifest.path.name
        )
        guard_diff = (
            unified_diff_text(guard.text or "", guard_text, guard.path.name)
            if guard_text != (guard.text or "")
            else ""
        )
        changed = manifest_text != self.manifest.text or guard_text != (
            guard.text or ""
        )
        reminder = (
            "dispatch (policy/self-PR): gh workflow run manual-dev-merge.yml "
            f"--ref {live_head_ref} -f channel_id={channel_id} "
            f"-f expected_head_sha={live_head_sha}; для PR, меняющих merger-код, "
            "--ref main (L2 §1.4); генератор не диспатчит"
        )
        if not changed:
            # Идемпотентность: свежий комментарий и guard уже на месте.
            return MutateOutcome(
                actions=[
                    MutateAction("noop", channel_id, repo, pr, "already up to date")
                ],
                changed=False,
                refused=False,
                notes=notes,
                reminder=reminder,
                manifest_text=self.manifest.text,
                guard_text=guard.text or "",
            )
        if write:
            self._self_toc(
                pr,
                live_state=(state, live_base_ref, live_head_ref, live_head_sha, files),
            )
            self._apply_mutation(
                manifest_text=manifest_text,
                guard_text=guard_text,
                expected_enabled=expected_enabled,
                blocks_delta=blocks_delta,
                label="self",
                replaced_comments=replaced_audit,
                inserted_comments=comment_lines if replaced_audit is not None else (),
            )
        return MutateOutcome(
            actions=[MutateAction(action, channel_id, repo, pr, "")],
            changed=True,
            refused=False,
            manifest_diff=manifest_diff,
            guard_diff=guard_diff,
            notes=notes,
            reminder=reminder,
            manifest_text=manifest_text,
            guard_text=guard_text,
        )

    def _self_toc(
        self,
        pr: int,
        *,
        live_state: tuple[str, str, str, str, list[str]],
    ) -> None:
        """Повторный live-GET PR перед записью self-канала (TOCTOU)."""
        state, base_ref, head_ref, head_sha, files = live_state
        fresh = self._fresh()
        pr_data = get_pull(fresh.api, SELF_REPO, pr)
        head = pr_data.get("head") if isinstance(pr_data.get("head"), dict) else {}
        base = pr_data.get("base") if isinstance(pr_data.get("base"), dict) else {}
        again = (
            str(pr_data.get("state") or ""),
            str(base.get("ref") or ""),
            str(head.get("ref") or ""),
            str(head.get("sha") or ""),
            list_pull_files(fresh.api, SELF_REPO, pr),
        )
        if again != live_state:
            raise ChannelGenError(
                f"TOCTOU: fah-manage-settings#{pr} changed during run "
                f"(state/base/head/files); nothing written (re-run self)"
            )

    # -------------------------------------------------------------- cleanup
    def cleanup(
        self,
        *,
        repos: Sequence[str] = (),
        all_records: bool = False,
        allow_backlog: Sequence[str] = (),
        write: bool = False,
    ) -> CleanupOutcome:
        """§3.4: enabled-на-merged/closed → disable + audit, backlog → W.

        Итерируются только enabled-записи (``--all`` добавляет disabled в
        отчёт и ничего не меняет).  404 = E-STALE-REPO (только enabled).
        Валидный backlog-маркер §5.3 или ``--allow-backlog`` оставляют канал
        enabled; под ``--strict`` это W-BACKLOG-finding (долг виден).
        По умолчанию dry-run; ``--write`` пишет манифест и guard enabled-set
        с post-write validation и авто-revert.
        """
        if self.api is None:
            raise ChannelGenError("cleanup требует live GitHub API")
        self._reload_local()
        guard = self._require_guard()
        policies = self.manifest.policies()  # strict schema: fail-closed
        allowed = set(allow_backlog)
        unknown = sorted(allowed - set(policies))
        if unknown:
            raise ChannelGenError(
                f"--allow-backlog: неизвестные каналы {unknown} (fail-closed)"
            )
        actions: list[MutateAction] = []
        findings: list[Finding] = []
        # (channel_id, repo, pr, state, merged_at, comment_line)
        targets: list[tuple[str, str, int, str, str | None, str]] = []
        for channel_id, policy in sorted(policies.items()):
            repo, number = policy.repository, policy.pr
            if repos and repo not in repos:
                continue
            if not policy.enabled:
                if all_records:
                    actions.append(
                        MutateAction(
                            "report",
                            channel_id,
                            repo,
                            number,
                            "disabled audit record (not touched)",
                        )
                    )
                continue
            marker = self.manifest.marker(channel_id)
            try:
                pr = get_pull(self.api, repo, number)
            except GitHubError as exc:
                if exc.status != 404:
                    raise
                findings.append(
                    Finding(
                        "E-STALE-REPO",
                        channel_id,
                        f"PR {repo}#{number} not found (404): repository "
                        "renamed/removed or PR deleted; enabled channel needs "
                        "a manual decision",
                    )
                )
                actions.append(
                    MutateAction(
                        "error", channel_id, repo, number, "PR not found (404)"
                    )
                )
                continue
            merged_at = pr.get("merged_at")
            state = str(pr.get("state") or "")
            date = pr_audit_date(pr)
            if merged_at:
                if channel_id in allowed:
                    actions.append(
                        MutateAction(
                            "backlog",
                            channel_id,
                            repo,
                            number,
                            "--allow-backlog: stays enabled",
                        )
                    )
                    findings.append(
                        Finding(
                            "W-BACKLOG",
                            channel_id,
                            f"enabled-on-merged kept by --allow-backlog "
                            f"(merged {date})",
                        )
                    )
                    continue
                if marker is not None:
                    parsed = parse_backlog_marker(marker)
                    if parsed is None:
                        findings.append(
                            Finding(
                                "E-BACKLOG-MARKER",
                                channel_id,
                                "enabled-on-merged marker must contain a "
                                "reason, 'owner <name>' and a YYYY-MM-DD date: "
                                f"{marker!r}",
                            )
                        )
                        actions.append(
                            MutateAction(
                                "error",
                                channel_id,
                                repo,
                                number,
                                "malformed enabled-on-merged marker; "
                                "fix or remove it manually",
                            )
                        )
                        continue
                    reason, owner, since = parsed
                    actions.append(
                        MutateAction(
                            "backlog",
                            channel_id,
                            repo,
                            number,
                            f"marker: {reason}; owner {owner}; since {since}",
                        )
                    )
                    findings.append(
                        Finding(
                            "W-BACKLOG",
                            channel_id,
                            f"enabled-on-merged marker: {reason}; "
                            f"owner {owner}; since {since}",
                        )
                    )
                    continue
                sha = str(pr.get("merge_commit_sha") or "")
                if not sha:
                    head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
                    sha = str(head.get("sha") or "unknown")
                actions.append(
                    MutateAction(
                        "disable",
                        channel_id,
                        repo,
                        number,
                        f"merged {date}; audit comment added",
                    )
                )
                targets.append(
                    (
                        channel_id,
                        repo,
                        number,
                        state,
                        merged_at,
                        disabled_comment(number, merged_sha=sha, date=date, closed=False),
                    )
                )
            elif state == "closed":
                actions.append(
                    MutateAction(
                        "disable",
                        channel_id,
                        repo,
                        number,
                        f"closed without merge {date}; audit comment added",
                    )
                )
                targets.append(
                    (
                        channel_id,
                        repo,
                        number,
                        state,
                        merged_at,
                        disabled_comment(
                            number, merged_sha=None, date=date, closed=True
                        ),
                    )
                )
            else:
                actions.append(
                    MutateAction(
                        "open", channel_id, repo, number, f"state={state or 'missing'}"
                    )
                )
        if not targets:
            return CleanupOutcome(
                actions=actions, findings=findings, changed=False
            )
        manifest_text = self.manifest.text
        for channel_id, _repo, _pr, _state, _merged, comment in targets:
            manifest_text = PolicyManifest.from_text(
                manifest_text, self.manifest.path
            ).with_disabled(channel_id, comment)
        guard_text = guard.text or ""
        for channel_id, *_rest in targets:
            guard_text = guard_remove_id(guard_text, ENABLED_GUARD_TEST, channel_id)
        guard_text = guard_set_asserts(
            guard_text, {channel_id: False for channel_id, *_rest in targets}
        )
        guard_text = guard_bump_counts(guard_text, 0, -len(targets))
        manifest_diff = unified_diff_text(
            self.manifest.text, manifest_text, self.manifest.path.name
        )
        guard_diff = unified_diff_text(guard.text or "", guard_text, guard.path.name)
        if write:
            self._cleanup_toc(targets)
            self._apply_mutation(
                manifest_text=manifest_text,
                guard_text=guard_text,
                expected_enabled={
                    channel_id: False for channel_id, *_rest in targets
                },
                blocks_delta=0,
                label="cleanup",
            )
        return CleanupOutcome(
            actions=actions,
            findings=findings,
            changed=True,
            written=write,
            manifest_diff=manifest_diff,
            guard_diff=guard_diff,
        )

    def _cleanup_toc(
        self,
        targets: Sequence[tuple[str, str, int, str, str | None, str]],
    ) -> None:
        """Повторный live-GET перед записью cleanup (TOCTOU, §3.1)."""
        fresh = self._fresh()
        for _channel_id, repo, number, state, merged_at, _comment in targets:
            try:
                pr = get_pull(fresh.api, repo, number)
            except GitHubError as exc:
                raise ChannelGenError(
                    f"TOCTOU: {repo}#{number} became unreadable "
                    f"({exc.status}) before write; nothing written"
                ) from exc
            again = (str(pr.get("state") or ""), pr.get("merged_at"))
            if again != (state, merged_at):
                raise ChannelGenError(
                    f"TOCTOU: {repo}#{number} state changed from "
                    f"{state}/{merged_at} to {again[0]}/{again[1]} during run; "
                    "nothing written (re-run cleanup)"
                )


# --------------------------------------------------------------------- output
SCAN_COLUMNS = ("channel", "pr", "head", "native", "files", "state", "verdict")


def format_scan(candidates: Sequence[Candidate]) -> str:
    rows: list[tuple[str, ...]] = []
    for candidate in candidates:
        verdict = candidate.verdict
        if candidate.detail:
            verdict += f" ({candidate.detail})"
        if candidate.warnings:
            verdict += " warn: " + ",".join(candidate.warnings)
        rows.append(
            (
                candidate.channel_id,
                f"#{candidate.pr}",
                candidate.head_sha[:12] or "-",
                ",".join(candidate.native_checks) or "-",
                str(len(candidate.allowed_paths)),
                candidate.mergeable_state or "unknown",
                verdict,
            )
        )
    widths = [
        max([len(header)] + [len(row[index]) for row in rows])
        for index, header in enumerate(SCAN_COLUMNS)
    ]
    lines = [
        "  ".join(header.ljust(width) for header, width in zip(SCAN_COLUMNS, widths)).rstrip()
    ]
    for row in rows:
        lines.append(
            "  ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip()
        )
    return "\n".join(lines)


def format_check(result: CheckResult) -> str:
    lines = [
        f"{finding.code} {finding.channel}: {finding.detail}"
        for finding in result.findings
    ]
    counts = result.counts()
    suffix = (
        " (--strict: warnings are errors; W-DUP advisory stays warn)"
        if result.strict
        else ""
    )
    lines.append(f"check: {counts['error']} error(s), {counts['warn']} warning(s){suffix}")
    return "\n".join(lines)


# ----------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Аудит/проверка/генерация manual-dev каналов "
        "(scan/check/add/self/cleanup)."
    )
    parser.add_argument(
        "command", choices=("scan", "check", "add", "cleanup", "self")
    )
    parser.add_argument("--manifest", default=str(DEFAULT_MANIFEST))
    parser.add_argument("--test", dest="guard_test", default=str(DEFAULT_GUARD_TEST))
    parser.add_argument(
        "--repo", action="append", default=[], help="owner/name (repeatable)"
    )
    parser.add_argument(
        "--pr", action="append", type=int, default=[], help="номер PR (repeatable)"
    )
    parser.add_argument(
        "--branch", default=None, help="self: ожидаемая ветка PR (default: live head.ref)"
    )
    parser.add_argument(
        "--update-branch",
        dest="update_branch",
        action="store_true",
        help="self: явно перебиндить head_ref на live ветку при переименовании",
    )
    parser.add_argument(
        "--allow-reused-head-ref",
        dest="allow_reused_head_ref",
        action="store_true",
        help="add: head_ref-коллизия с disabled записью (аудит-комментарий)",
    )
    parser.add_argument("--issue", type=int, default=None, help="add: issue контекст")
    parser.add_argument(
        "--issue-repo", dest="issue_repo", default=None, help="add: репо issue"
    )
    parser.add_argument(
        "--allow-backlog",
        dest="allow_backlog",
        action="append",
        default=[],
        help="cleanup: оставить канал enabled (backlog), repeatable",
    )
    parser.add_argument("--json", action="store_true", help="машиночитаемый вывод")
    parser.add_argument(
        "--strict", action="store_true", help="WARN считать ERROR (для CI)"
    )
    parser.add_argument(
        "--offline", action="store_true", help="check без API: только статика"
    )
    parser.add_argument(
        "--all", dest="all_records", action="store_true", help="включая disabled"
    )
    parser.add_argument(
        "--require-guard",
        action="store_true",
        help="отсутствие guard-теста = ERROR",
    )
    parser.add_argument("--limit", type=int, default=None, help="максимум PR на repo")
    parser.add_argument(
        "--native-check",
        action="append",
        default=[],
        help="override native checks (repeatable, для неизвестных repo)",
    )
    parser.add_argument(
        "--channel-id", default=None, help="override channel id (коллизии)"
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="применить изменения (add/self); по умолчанию dry-run: unified diff",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="поведение по умолчанию; no-op"
    )
    return parser


def _make_gh() -> GitHub:
    token = (
        os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    ).strip()
    if not token:
        raise ChannelGenError(
            "GH_TOKEN/GITHUB_TOKEN не задан; без токена доступен только "
            "check --offline"
        )
    return GitHub(token=token)


def report_mutation(
    outcome: MutateOutcome, *, command: str, json_output: bool, write: bool
) -> int:
    """Печать итога add/self; exit 1 при отказе, иначе 0."""
    if json_output:
        payload = {
            "command": command,
            "write": write,
            "changed": outcome.changed,
            "refused": outcome.refused,
            "actions": [asdict(action) for action in outcome.actions],
            "notes": list(outcome.notes),
        }
        if outcome.reminder:
            payload["reminder"] = outcome.reminder
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for action in outcome.actions:
            line = f"{action.action}: {action.channel} ({action.repo}#{action.pr})"
            if action.detail:
                line += f": {action.detail}"
            print(line)
        for note in outcome.notes:
            print(f"note: {note}")
        if outcome.manifest_diff:
            print(outcome.manifest_diff)
        if outcome.guard_diff:
            print(outcome.guard_diff)
        if outcome.reminder:
            print(outcome.reminder)
        if outcome.refused:
            print("refused: no files written", file=sys.stderr)
        elif not outcome.changed:
            print("no changes")
        elif not write:
            print("dry-run: no files written (pass --write to apply)")
    return 1 if outcome.refused else 0


def report_cleanup(
    outcome: CleanupOutcome, *, json_output: bool, write: bool, strict: bool
) -> int:
    """Печать итога cleanup; exit 1 при ERROR (или WARN под --strict)."""
    counts = {"error": 0, "warn": 0}
    for finding in outcome.findings:
        counts[finding.effective_severity(strict)] += 1
    exit_code = 1 if counts["error"] else 0
    if json_output:
        print(
            json.dumps(
                {
                    "command": "cleanup",
                    "write": write,
                    "strict": strict,
                    "changed": outcome.changed,
                    "written": outcome.written,
                    "exit_code": exit_code,
                    "counts": counts,
                    "actions": [asdict(action) for action in outcome.actions],
                    "findings": [finding.as_json() for finding in outcome.findings],
                    "notes": list(outcome.notes),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return exit_code
    for action in outcome.actions:
        line = f"{action.action}: {action.channel} ({action.repo}#{action.pr})"
        if action.detail:
            line += f": {action.detail}"
        print(line)
    for finding in outcome.findings:
        print(f"{finding.code} {finding.channel}: {finding.detail}")
    for note in outcome.notes:
        print(f"note: {note}")
    if outcome.manifest_diff:
        print(outcome.manifest_diff)
    if outcome.guard_diff:
        print(outcome.guard_diff)
    suffix = " (--strict: warnings are errors)" if strict else ""
    print(
        f"cleanup: {counts['error']} error(s), {counts['warn']} warning(s){suffix}"
    )
    if not outcome.changed:
        print("no changes")
    elif not write:
        print("dry-run: no files written (pass --write to apply)")
    else:
        print("written: manifest + guard updated")
    return exit_code


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        manifest = PolicyManifest(args.manifest)
        guard = GuardTest(args.guard_test)

        if args.command == "cleanup":
            if args.offline:
                raise ChannelGenError(
                    "cleanup требует live GitHub API (--offline не поддерживается)"
                )
            if args.write and args.dry_run:
                raise ChannelGenError("--write и --dry-run взаимоисключающие")
            generator = ChannelGen(
                ApiCache(_make_gh()),
                manifest,
                guard,
                native_override=args.native_check,
                channel_id_override=args.channel_id,
            )
            outcome = generator.cleanup(
                repos=args.repo,
                all_records=args.all_records,
                allow_backlog=args.allow_backlog,
                write=args.write,
            )
            return report_cleanup(
                outcome,
                json_output=args.json,
                write=args.write,
                strict=args.strict,
            )

        if args.command in ("add", "self"):
            if args.offline:
                raise ChannelGenError(
                    f"{args.command} требует live GitHub API (--offline не поддерживается)"
                )
            if args.write and args.dry_run:
                raise ChannelGenError("--write и --dry-run взаимоисключающие")
            generator = ChannelGen(
                ApiCache(_make_gh()),
                manifest,
                guard,
                native_override=args.native_check,
                channel_id_override=args.channel_id,
            )
            if args.command == "add":
                if len(args.repo) != 1:
                    raise ChannelGenError(
                        "add требует ровно один --repo (батч — по --pr)"
                    )
                if not args.pr:
                    raise ChannelGenError("add требует хотя бы один --pr")
                if bool(args.issue) != bool(args.issue_repo):
                    raise ChannelGenError(
                        "--issue и --issue-repo должны быть заданы вместе"
                    )
                outcome = generator.add(
                    args.repo[0],
                    args.pr,
                    write=args.write,
                    allow_reused_head_ref=args.allow_reused_head_ref,
                    issue=args.issue,
                    issue_repo=args.issue_repo,
                )
            else:
                if len(args.pr) != 1:
                    raise ChannelGenError("self требует ровно один --pr")
                outcome = generator.self_channel(
                    args.pr[0],
                    branch=args.branch,
                    update_branch=args.update_branch,
                    write=args.write,
                )
            return report_mutation(
                outcome, command=args.command, json_output=args.json, write=args.write
            )

        if args.command == "scan":
            if args.write or args.dry_run:
                print(
                    "channel_gen: scan is read-only; --write/--dry-run ignored",
                    file=sys.stderr,
                )
            if args.pr and not args.repo:
                raise ChannelGenError("--pr требует хотя бы один --repo")
            generator = ChannelGen(
                ApiCache(_make_gh()),
                manifest,
                guard,
                native_override=args.native_check,
                channel_id_override=args.channel_id,
            )
            repos = args.repo or list(DEFAULT_REPOS)
            candidates = generator.scan(repos, args.pr, limit=args.limit)
            if args.json:
                print(
                    json.dumps(
                        [candidate.as_json() for candidate in candidates],
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                print(format_scan(candidates))
            return 0

        # check
        if args.write or args.dry_run:
            print(
                "channel_gen: check is read-only; --write/--dry-run ignored",
                file=sys.stderr,
            )
        api = None if args.offline else ApiCache(_make_gh())
        generator = ChannelGen(
            api,
            manifest,
            guard,
            native_override=args.native_check,
            channel_id_override=args.channel_id,
        )
        result = generator.check(
            offline=args.offline,
            strict=args.strict,
            all_records=args.all_records,
            require_guard=args.require_guard,
            repos=args.repo,
            prs=args.pr,
        )
        if args.json:
            print(json.dumps(result.as_json(), ensure_ascii=False, indent=2))
        else:
            print(format_check(result))
        return result.exit_code()
    except ChannelGenError as exc:
        print(f"channel_gen: {exc}", file=sys.stderr)
        return 2
    except GitHubError as exc:
        print(
            f"channel_gen: GitHub API error {exc.status} for {exc.url}: "
            f"{exc.body[:300]}",
            file=sys.stderr,
        )
        if exc.status in (403, 429):
            print(
                "channel_gen: rate limit не ретраится; проверьте "
                "X-RateLimit-Reset и лимиты токена",
                file=sys.stderr,
            )
        return 2
    except ManualDevMergeError as exc:
        print(f"channel_gen: {exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        # gh.py бросает голый RuntimeError на network error/invalid JSON:
        # это операционная ошибка §3.6 (exit 2), а не traceback.
        print(f"channel_gen: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
