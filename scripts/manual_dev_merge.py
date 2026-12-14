#!/usr/bin/env python3
"""Доверенный merge для замороженных manual-development каналов.

Это отдельный узкий контур для dev-PR, которые нельзя закрыть обычным
``kernel-merge`` (у него allow-list только для harness-core).  Политика
канала хранится в ``manual-dev-channels.yml``; workflow_dispatch передаёт
только ``channel_id`` и ожидаемый ``expected_head_sha``.

Все гейты обязательны и fail-closed:

1. PR открыт, не draft, принадлежит ровно замороженному repository;
   base/head ref, номер PR и exact 40-символьный head SHA совпадают с
   каналом и входом оператора; fork/base-repo mismatch запрещены.  На
   первом снимке допускается ``mergeable_state=blocked``: обязательный
   meta-review ещё не запускался, поэтому GitHub блокирует merge до
   dispatch.  ``mergeable=false/null`` и ``dirty/unknown`` отклоняются
   всегда;
2. состав файлов читается полностью, проверяется на immune-пути
   ``manage-settings/``/``verify/`` и, если канал задаёт exact-set, должен
   совпасть с ним буквально;
3. pause state ``HARNESS_PAUSED`` известен (``true``/``false``) в trusted
   manage-repo и в target-repo; отсутствие/ошибка/мусор = fail-closed;
4. каждый native check канала завершён успешно на exact SHA и создан App,
   отличным от reviewer и merger;
5. merger сам отправляет ``meta-review`` в fah-verify с mode=manual-channel,
   channel_id и issue-контекстом: обычные каналы — repository_dispatch, frozen
   bootstrap-канал ``fah-verify-1`` — workflow_dispatch ``meta-review.yml`` на
   ``policy.head_ref`` (legacy bridge ложно трактует repository_dispatch).
   Вердиком считается только НОВЫЙ check run reviewer App на exact SHA,
   success, с details_url, указывающим на workflow run в fah-verify; старый
   success не переносится;
6. для канала без issue PR title и body обязаны быть non-empty, иначе
   reviewer не получает self-contained контекст и merge запрещён;
7. непосредственно перед merge PR, paths, pause, native checks и новый
   review перечитываются; base SHA также должен остаться тем же.  На этом
   TOCTOU-снимке ``blocked`` уже не принимается: mergeable_state обязан быть
   ``clean`` или ``unstable``.  Merge API получает exact ``sha`` head SHA.

Процесс не поддерживает FORCE, rebase, issue labels/close/delete и произвольный
repository.  Неизвестный или disabled канал всегда отклоняется.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from gh import GitHub, GitHubError  # noqa: E402

OWNER = "free-autonomy-harness"
VERIFY_REPO = "free-autonomy-harness/fah-verify"
REVIEW_CHECK_NAME = "meta-review"
# Bootstrap-канал: reviewer workflow в fah-verify ещё не знает
# repository_dispatch manual-channel (legacy kernel-оценка bridge), поэтому
# первый прогон запускается напрямую через workflow_dispatch meta-review.yml.
BOOTSTRAP_CHANNEL_ID = "fah-verify-1"
BOOTSTRAP_WORKFLOW = "meta-review.yml"
PAUSE_VARIABLE = "HARNESS_PAUSED"
DEFAULT_MANIFEST = ROOT / "manual-dev-channels.yml"
DEFAULT_REVIEW_WAIT_SECONDS = 1500.0
DEFAULT_POLL_SECONDS = 10.0
MAX_CHECK_RUN_PAGES = 50
MAX_FILE_PAGES = 40

CHANNEL_ID_RE = re.compile(r"^[a-z0-9](?:[a-z0-9._-]{0,62}[a-z0-9])?$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
CHECK_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")

IMMUNE_PATH_EXACT = frozenset({"manage-settings", "verify"})
IMMUNE_PATH_PREFIXES = ("manage-settings/", "verify/")
BAD_PATCH_MARKERS = (
    "new file mode",
    "deleted file mode",
    "old mode ",
    "new mode ",
    "rename from ",
    "rename to ",
    "copy from ",
    "copy to ",
    "Subproject commit",
    "GIT binary patch",
)
ALLOWED_FILE_STATUSES = frozenset({"added", "modified", "removed"})

# Initial snapshot may be `blocked`: the mandatory meta-review has not been
# dispatched yet, so GitHub refuses merge until this merger reviews the PR.
# The TOCTOU snapshot before PUT merge stays strict.
INITIAL_MERGEABLE_STATES = frozenset({"clean", "unstable", "blocked"})
FINAL_MERGEABLE_STATES = frozenset({"clean", "unstable"})

TOP_LEVEL_KEYS = frozenset({"version", "owner", "channels"})
CHANNEL_KEYS = frozenset(
    {
        "enabled",
        "repository",
        "base_ref",
        "head_ref",
        "pr",
        "native_checks",
        "issue",
        "issue_repo",
        "allowed_paths",
    }
)


class ManualDevMergeError(RuntimeError):
    """Fail-closed отказ: merge не должен выполняться."""


@dataclass(frozen=True)
class ChannelPolicy:
    channel_id: str
    enabled: bool
    repository: str
    base_ref: str
    head_ref: str
    pr: int
    native_checks: tuple[str, ...]
    issue: int | None
    issue_repo: str | None
    allowed_paths: tuple[str, ...] | None


# --------------------------------------------------------------------- policy
def _normalize_literal_path(raw: str, *, context: str) -> str:
    """Literal path без нормализации: path-alias не должен проходить scope."""
    path = str(raw or "")
    if path != path.strip() or not path:
        raise ManualDevMergeError(f"{context}: небезопасный путь {raw!r}")
    if "\\" in path or path.startswith("/") or path.startswith("./"):
        raise ManualDevMergeError(f"{context}: небезопасный путь {raw!r}")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ManualDevMergeError(f"{context}: небезопасный путь {raw!r}")
    return path


def _validate_ref(raw: Any, *, field: str) -> str:
    if not isinstance(raw, str):
        raise ManualDevMergeError(f"{field}: ожидается строка, got {raw!r}")
    value = raw
    if not REF_RE.fullmatch(value):
        raise ManualDevMergeError(f"{field}: небезопасное имя ветки {raw!r}")
    if value.endswith("/") or "//" in value or ".." in value or "@{" in value:
        raise ManualDevMergeError(f"{field}: небезопасное имя ветки {raw!r}")
    return value


def _validate_repo(raw: Any, *, field: str) -> str:
    if not isinstance(raw, str):
        raise ManualDevMergeError(f"{field}: ожидается owner/repo строка, got {raw!r}")
    value = raw
    if not REPO_RE.fullmatch(value):
        raise ManualDevMergeError(f"{field}: ожидается owner/repo, got {raw!r}")
    if value.split("/", 1)[0].casefold() != OWNER.casefold():
        raise ManualDevMergeError(
            f"{field}: repository должен принадлежать {OWNER}, got {value!r}"
        )
    return value


def _validate_channel(channel_id: str, raw: Any) -> ChannelPolicy:
    if not CHANNEL_ID_RE.fullmatch(channel_id):
        raise ManualDevMergeError(f"небезопасный channel_id {channel_id!r}")
    if not isinstance(raw, dict):
        raise ManualDevMergeError(f"channel {channel_id!r}: policy должен быть mapping")
    unknown = sorted(set(raw) - CHANNEL_KEYS)
    if unknown:
        raise ManualDevMergeError(
            f"channel {channel_id!r}: неизвестные поля: {', '.join(unknown)}"
        )
    missing = sorted(CHANNEL_KEYS - set(raw))
    if missing:
        raise ManualDevMergeError(
            f"channel {channel_id!r}: отсутствуют поля: {', '.join(missing)}"
        )

    enabled = raw["enabled"]
    if not isinstance(enabled, bool):
        raise ManualDevMergeError(f"channel {channel_id!r}: enabled должен быть boolean")

    repository = _validate_repo(raw["repository"], field=f"channel {channel_id}: repository")
    base_ref = _validate_ref(raw["base_ref"], field=f"channel {channel_id}: base_ref")
    head_ref = _validate_ref(raw["head_ref"], field=f"channel {channel_id}: head_ref")

    pr_raw = raw["pr"]
    if isinstance(pr_raw, bool) or not isinstance(pr_raw, int) or pr_raw <= 0:
        raise ManualDevMergeError(f"channel {channel_id!r}: pr должен быть положительным int")
    pr = int(pr_raw)

    native_raw = raw["native_checks"]
    if not isinstance(native_raw, list) or not native_raw:
        raise ManualDevMergeError(
            f"channel {channel_id!r}: native_checks должен быть непустым списком"
        )
    native_checks: list[str] = []
    for item in native_raw:
        if not isinstance(item, str):
            raise ManualDevMergeError(
                f"channel {channel_id!r}: native check должен быть строкой, got {item!r}"
            )
        name = item
        if not CHECK_NAME_RE.fullmatch(name):
            raise ManualDevMergeError(
                f"channel {channel_id!r}: небезопасное имя native check {item!r}"
            )
        if name in native_checks:
            raise ManualDevMergeError(
                f"channel {channel_id!r}: duplicate native check {name!r}"
            )
        native_checks.append(name)

    issue_raw = raw["issue"]
    issue_repo_raw = raw["issue_repo"]
    if issue_raw is None:
        issue = None
    elif isinstance(issue_raw, bool) or not isinstance(issue_raw, int) or issue_raw <= 0:
        raise ManualDevMergeError(
            f"channel {channel_id!r}: issue должен быть положительным int или null"
        )
    else:
        issue = int(issue_raw)
    if issue_repo_raw is None:
        issue_repo = None
    else:
        issue_repo = _validate_repo(
            issue_repo_raw, field=f"channel {channel_id}: issue_repo"
        )
    if bool(issue) != bool(issue_repo):
        raise ManualDevMergeError(
            f"channel {channel_id!r}: issue и issue_repo должны быть оба или оба null"
        )

    paths_raw = raw["allowed_paths"]
    if paths_raw is None:
        allowed_paths = None
    else:
        if not isinstance(paths_raw, list) or not paths_raw:
            raise ManualDevMergeError(
                f"channel {channel_id!r}: allowed_paths должен быть списком или null"
            )
        path_list: list[str] = []
        for item in paths_raw:
            if not isinstance(item, str):
                raise ManualDevMergeError(
                    f"channel {channel_id}: allowed path должен быть строкой, got {item!r}"
                )
            path = _normalize_literal_path(
                item, context=f"channel {channel_id}: allowed_paths"
            )
            if path in path_list:
                raise ManualDevMergeError(
                    f"channel {channel_id!r}: duplicate allowed path {path!r}"
                )
            path_list.append(path)
        allowed_paths = tuple(path_list)

    return ChannelPolicy(
        channel_id=channel_id,
        enabled=enabled,
        repository=repository,
        base_ref=base_ref,
        head_ref=head_ref,
        pr=pr,
        native_checks=tuple(native_checks),
        issue=issue,
        issue_repo=issue_repo,
        allowed_paths=allowed_paths,
    )


def load_policy(path: Path) -> dict[str, ChannelPolicy]:
    """Загрузить strict frozen policy; неизвестные/пропущенные поля = reject."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ManualDevMergeError(f"cannot read channel policy {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ManualDevMergeError("channel policy должен быть YAML mapping")
    unknown = sorted(set(raw) - TOP_LEVEL_KEYS)
    if unknown:
        raise ManualDevMergeError(f"channel policy: неизвестные поля: {', '.join(unknown)}")
    missing = sorted(TOP_LEVEL_KEYS - set(raw))
    if missing:
        raise ManualDevMergeError(
            f"channel policy: отсутствуют поля: {', '.join(missing)}"
        )
    version = raw["version"]
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        raise ManualDevMergeError(f"unsupported channel policy version: {version!r}")
    if raw["owner"] != OWNER:
        raise ManualDevMergeError(
            f"channel policy owner должен быть {OWNER!r}, got {raw['owner']!r}"
        )
    channels_raw = raw["channels"]
    if not isinstance(channels_raw, dict) or not channels_raw:
        raise ManualDevMergeError("channel policy: channels должен быть непустым mapping")
    policies: dict[str, ChannelPolicy] = {}
    for channel_id, channel_raw in channels_raw.items():
        if not isinstance(channel_id, str):
            raise ManualDevMergeError(
                f"channel policy: channel_id должен быть строкой, got {channel_id!r}"
            )
        key = channel_id
        if key in policies:
            raise ManualDevMergeError(f"duplicate channel_id {key!r}")
        policies[key] = _validate_channel(key, channel_raw)
    return policies


def get_channel(
    policies: dict[str, ChannelPolicy], channel_id: str
) -> ChannelPolicy:
    if not CHANNEL_ID_RE.fullmatch(str(channel_id or "")):
        raise ManualDevMergeError(f"небезопасный channel_id {channel_id!r}")
    policy = policies.get(str(channel_id))
    if policy is None:
        raise ManualDevMergeError(
            f"unknown channel_id {channel_id!r} — merge запрещён (fail-closed)"
        )
    if not policy.enabled:
        raise ManualDevMergeError(
            f"channel {channel_id!r} disabled — merge запрещён до включения bridge"
        )
    return policy


# ----------------------------------------------------------------------- API
def get_pr(gh: Any, policy: ChannelPolicy) -> dict[str, Any]:
    data = gh.get(f"/repos/{policy.repository}/pulls/{policy.pr}") or {}
    if not isinstance(data, dict):
        raise ManualDevMergeError("GitHub вернул неожиданный payload PR")
    return data


def validate_pr(
    pr: dict[str, Any],
    policy: ChannelPolicy,
    expected_head_sha: str,
    *,
    allow_blocked: bool = False,
) -> tuple[str, str]:
    """Проверить exact repository/base/head/PR/SHA и reject fork/scope drift.

    ``allow_blocked=True`` используется только для первого снимка: GitHub
    помечает PR как ``blocked``, пока не запущен обязательный meta-review.
    Merger сам отправляет dispatch, поэтому initial ``blocked`` допустим.
    Перед merge (TOCTOU) вызов идёт со значением по умолчанию: принимаются
    только ``clean``/``unstable``.  ``mergeable`` false/null и
    ``dirty``/``unknown`` отклоняются в обоих режимах.
    """
    number = pr.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number != policy.pr:
        raise ManualDevMergeError(
            f"PR number mismatch: policy={policy.pr}, API={number!r}"
        )
    state = str(pr.get("state") or "")
    if state != "open":
        raise ManualDevMergeError(f"PR не открыт (state={state or 'missing'})")
    if pr.get("merged") or pr.get("merged_at"):
        raise ManualDevMergeError("PR уже смержен")
    if bool(pr.get("draft")):
        raise ManualDevMergeError("draft PR нельзя merge в manual-channel")

    base = pr.get("base") or {}
    head = pr.get("head") or {}
    base_repo = str((base.get("repo") or {}).get("full_name") or "")
    head_repo = str((head.get("repo") or {}).get("full_name") or "")
    if base_repo.casefold() != policy.repository.casefold():
        raise ManualDevMergeError(
            f"base repo mismatch: expected {policy.repository}, got {base_repo or 'missing'}"
        )
    if head_repo.casefold() != policy.repository.casefold():
        raise ManualDevMergeError(
            f"head repo mismatch/fork: expected {policy.repository}, got {head_repo or 'missing'}"
        )
    base_ref = str(base.get("ref") or "")
    head_ref = str(head.get("ref") or "")
    if base_ref != policy.base_ref:
        raise ManualDevMergeError(
            f"base ref mismatch: expected {policy.base_ref!r}, got {base_ref!r}"
        )
    if head_ref != policy.head_ref:
        raise ManualDevMergeError(
            f"head ref mismatch: expected {policy.head_ref!r}, got {head_ref!r}"
        )

    head_sha = str(head.get("sha") or "")
    if not SHA_RE.fullmatch(expected_head_sha):
        raise ManualDevMergeError(
            "expected_head_sha должен быть exact 40-символьным lowercase SHA"
        )
    if head_sha != expected_head_sha:
        raise ManualDevMergeError(
            f"stale/incorrect head SHA: expected {expected_head_sha}, got {head_sha or 'missing'}"
        )
    base_sha = str(base.get("sha") or "")
    if not SHA_RE.fullmatch(base_sha):
        raise ManualDevMergeError(
            f"у PR нет exact base SHA: got {base_sha or 'missing'}"
        )

    mergeable_state = str(pr.get("mergeable_state") or "")
    allowed_states = (
        INITIAL_MERGEABLE_STATES if allow_blocked else FINAL_MERGEABLE_STATES
    )
    if mergeable_state not in allowed_states:
        raise ManualDevMergeError(
            f"PR не mergeable (mergeable_state={mergeable_state or 'missing'})"
        )
    if pr.get("mergeable") is not True:
        raise ManualDevMergeError("PR не mergeable")
    return head_sha, base_sha


def validate_pr_context(pr: dict[str, Any], policy: ChannelPolicy) -> None:
    """Для канала без issue reviewer обязан получить title и body PR.

    Issue-less channel intentionally carries its complete task context in the
    PR itself. Empty title/body would leave the independent reviewer without
    evidence and must be rejected before dispatch (and rechecked before merge).
    """
    if policy.issue is not None:
        return
    title = str(pr.get("title") or "").strip()
    body = str(pr.get("body") or "").strip()
    if not title:
        raise ManualDevMergeError(
            "канал без issue требует non-empty PR title — reviewer не получил контекст"
        )
    if not body:
        raise ManualDevMergeError(
            "канал без issue требует non-empty PR body — reviewer не получил контекст"
        )


def list_check_runs(gh: Any, repo: str, sha: str, name: str) -> list[dict[str, Any]]:
    """Все check runs с точным именем на указанном commit; все страницы."""
    runs: list[dict[str, Any]] = []
    page = 1
    query = urllib.parse.urlencode(
        {
            "check_name": name,
            "filter": "all",
            "per_page": "100",
            "page": str(page),
        }
    )
    while True:
        data = gh.get(
            f"/repos/{repo}/commits/{sha}/check-runs?{query}"
        ) or {}
        if not isinstance(data, dict):
            raise ManualDevMergeError("GitHub вернул неожиданный payload check runs")
        page_runs = data.get("check_runs") or []
        if not isinstance(page_runs, list):
            raise ManualDevMergeError("GitHub вернул неожиданный payload check runs")
        runs.extend(run for run in page_runs if isinstance(run, dict))
        if len(page_runs) < 100:
            break
        page += 1
        if page > MAX_CHECK_RUN_PAGES:
            raise ManualDevMergeError("слишком много страниц check runs")
        query = urllib.parse.urlencode(
            {
                "check_name": name,
                "filter": "all",
                "per_page": "100",
                "page": str(page),
            }
        )
    return runs


def _run_id(run: dict[str, Any]) -> int:
    try:
        return int(run.get("id") or 0)
    except (TypeError, ValueError):
        return 0


def _run_app_id(run: dict[str, Any]) -> int:
    try:
        return int((run.get("app") or {}).get("id") or 0)
    except (TypeError, ValueError):
        return 0


def native_check_verdict(
    gh: Any,
    policy: ChannelPolicy,
    head_sha: str,
    *,
    reviewer_app_id: int,
    manage_app_id: int,
) -> dict[str, Any]:
    """Native checks: exact name/SHA, success, App не reviewer/manager."""
    details: dict[str, Any] = {}
    for name in policy.native_checks:
        runs = [
            run
            for run in list_check_runs(gh, policy.repository, head_sha, name)
            if str(run.get("name") or "") == name
            and str(run.get("head_sha") or "") == head_sha
        ]
        if not runs:
            raise ManualDevMergeError(
                f"native check {name!r} на exact SHA {head_sha[:12]} не найден"
            )
        latest = max(runs, key=_run_id)
        app_id = _run_app_id(latest)
        status = str(latest.get("status") or "")
        conclusion = str(latest.get("conclusion") or "")
        details[name] = {
            "id": _run_id(latest),
            "app_id": app_id,
            "status": status,
            "conclusion": conclusion,
        }
        if app_id <= 0:
            raise ManualDevMergeError(
                f"native check {name!r}: App identity отсутствует — provenance неизвестен"
            )
        if app_id in (reviewer_app_id, manage_app_id):
            raise ManualDevMergeError(
                f"native check {name!r}: App {app_id} совпадает с reviewer/manager"
            )
        if status != "completed" or conclusion != "success":
            raise ManualDevMergeError(
                f"native check {name!r} неуспешен ({status}/{conclusion or 'none'})"
            )
    return details


def get_pr_files(
    gh: Any, policy: ChannelPolicy, pr: dict[str, Any]
) -> list[dict[str, Any]]:
    """Полный список файлов PR; count из PR payload обязан совпасть."""
    entries: list[dict[str, Any]] = []
    page = 1
    while True:
        data = gh.get(
            f"/repos/{policy.repository}/pulls/{policy.pr}/files?per_page=100&page={page}"
        ) or []
        if not isinstance(data, list):
            raise ManualDevMergeError("GitHub вернул неожиданный payload файлов PR")
        entries.extend(item for item in data if isinstance(item, dict))
        if len(data) < 100:
            break
        page += 1
        if page > MAX_FILE_PAGES:
            raise ManualDevMergeError("слишком много страниц файлов PR")
    expected_count = pr.get("changed_files")
    if (
        isinstance(expected_count, bool)
        or not isinstance(expected_count, int)
        or expected_count <= 0
    ):
        raise ManualDevMergeError(
            f"PR changed_files отсутствует или имеет неожиданный тип: "
            f"{expected_count!r}"
        )
    if expected_count != len(entries):
        raise ManualDevMergeError(
            f"неполный список файлов PR: API={len(entries)}, PR={expected_count}"
        )
    return entries


def check_file_entries(entries: list[dict[str, Any]]) -> list[str]:
    """Literal paths + безопасный diff entry; никаких path aliases/rename."""
    if not entries:
        raise ManualDevMergeError("PR пустой — нечего merge")
    names: list[str] = []
    for entry in entries:
        name = _normalize_literal_path(
            str(entry.get("filename") or ""), context="PR files"
        )
        status = str(entry.get("status") or "")
        if status not in ALLOWED_FILE_STATUSES:
            raise ManualDevMergeError(
                f"file {name!r}: status {status or 'missing'!r} не поддерживается"
            )
        if entry.get("previous_filename"):
            raise ManualDevMergeError(
                f"file {name!r}: rename/copy запрещены (previous_filename)"
            )
        if status in ("added", "modified"):
            patch = entry.get("patch")
            if not isinstance(patch, str) or not patch.strip():
                raise ManualDevMergeError(
                    f"file {name!r}: GitHub не отдал textual patch — merge запрещён"
                )
            for marker in BAD_PATCH_MARKERS:
                if marker in patch:
                    raise ManualDevMergeError(
                        f"file {name!r}: patch содержит запрещённый marker {marker!r}"
                    )
        if name in names:
            raise ManualDevMergeError(f"duplicate PR path {name!r}")
        names.append(name)
    return names


def check_path_policy(names: list[str], policy: ChannelPolicy) -> None:
    """Exact-set path policy + universal immune paths."""
    offenders = [
        name
        for name in names
        if name.casefold() in IMMUNE_PATH_EXACT
        or any(name.casefold().startswith(prefix) for prefix in IMMUNE_PATH_PREFIXES)
    ]
    if offenders:
        raise ManualDevMergeError(
            "PR затрагивает immune-пути (manage-settings/verify): "
            + ", ".join(sorted(offenders))
        )
    if policy.allowed_paths is None:
        return
    actual = set(names)
    expected = set(policy.allowed_paths)
    if actual != expected:
        missing = sorted(expected - actual)
        extra = sorted(actual - expected)
        details: list[str] = []
        if missing:
            details.append("missing=" + ", ".join(missing))
        if extra:
            details.append("extra=" + ", ".join(extra))
        raise ManualDevMergeError(
            "path scope mismatch: " + "; ".join(details or ["sets differ"])
        )


# --------------------------------------------------------------------- pause
def _parse_pause_value(value: Any, *, source: str) -> bool:
    text = str(value or "").strip().lower()
    if text == "true":
        return True
    if text == "false":
        return False
    raise ManualDevMergeError(
        f"pause state {source}: неизвестное значение {value!r} — merge запрещён"
    )


def pause_state(
    gh: Any,
    policy: ChannelPolicy,
    *,
    explicit_value: str | None,
) -> tuple[bool, str]:
    """Trusted manage value + target variable; unknown/missing = fail-closed."""
    if explicit_value is None or not str(explicit_value).strip():
        raise ManualDevMergeError(
            f"pause state {PAUSE_VARIABLE}: trusted manage-repo value отсутствует"
        )
    manage_paused = _parse_pause_value(
        explicit_value, source="manage-repo workflow variable"
    )
    try:
        data = gh.get(
            f"/repos/{policy.repository}/actions/variables/{PAUSE_VARIABLE}"
        ) or {}
    except GitHubError as exc:
        if manage_paused and exc.status in (403, 404):
            return True, (
                f"manage-repo={explicit_value!r}; target-repo variable unavailable "
                f"({exc.status})"
            )
        raise ManualDevMergeError(
            f"pause state {PAUSE_VARIABLE} в {policy.repository} неизвестен "
            f"(GitHub {exc.status}) — merge запрещён"
        ) from exc
    if not isinstance(data, dict):
        raise ManualDevMergeError(
            f"pause state {PAUSE_VARIABLE} в {policy.repository}: неожиданный payload"
        )
    target_value = data.get("value")
    if target_value is None:
        raise ManualDevMergeError(
            f"pause state {PAUSE_VARIABLE} в {policy.repository} не задан — unknown"
        )
    target_paused = _parse_pause_value(
        target_value, source=f"target repo {policy.repository}"
    )
    paused = manage_paused or target_paused
    source = (
        f"manage-repo={str(explicit_value).strip()!r}; "
        f"target repo={str(target_value).strip()!r}"
    )
    return paused, source


# -------------------------------------------------------------------- review
def _review_details_url_ok(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(str(url or ""))
    except ValueError:
        return False
    if parsed.scheme != "https" or parsed.netloc.casefold() != "github.com":
        return False
    prefix = f"/{VERIFY_REPO}/actions/runs/"
    if not parsed.path.startswith(prefix):
        return False
    run_id = parsed.path[len(prefix) :]
    return bool(run_id) and run_id.isdigit() and int(run_id) > 0


def review_runs_for_sha(
    runs: list[dict[str, Any]],
    head_sha: str,
    reviewer_app_id: int,
    baseline_ids: set[int],
) -> list[dict[str, Any]]:
    """Только новые runs reviewer App на exact SHA."""
    return [
        run
        for run in runs
        if str(run.get("name") or "") == REVIEW_CHECK_NAME
        and str(run.get("head_sha") or "") == head_sha
        and _run_id(run) not in baseline_ids
        and _run_app_id(run) == reviewer_app_id
    ]


def review_verdict(
    runs: list[dict[str, Any]],
    head_sha: str,
    reviewer_app_id: int,
    baseline_ids: set[int],
) -> tuple[bool, str, dict[str, Any] | None]:
    """Latest NEW trusted run: exact SHA + success + fah-verify details_url."""
    candidates = review_runs_for_sha(
        runs, head_sha, reviewer_app_id, baseline_ids
    )
    if not candidates:
        return False, "новый meta-review от reviewer App на exact SHA не найден", None
    latest = max(candidates, key=_run_id)
    status = str(latest.get("status") or "")
    conclusion = str(latest.get("conclusion") or "")
    details_url = str(latest.get("details_url") or "")
    if status != "completed":
        return False, f"новый meta-review ещё не завершён ({status})", latest
    if conclusion != "success":
        return False, f"новый meta-review неуспешен ({conclusion or 'none'})", latest
    if not _review_details_url_ok(details_url):
        return False, (
            "новый meta-review имеет неверный details_url: ожидается workflow run "
            f"в {VERIFY_REPO}, got {details_url!r}"
        ), latest
    return True, (
        f"новый meta-review=success (App {reviewer_app_id}, exact SHA, "
        f"details_url={details_url})"
    ), latest


def _dispatch_bootstrap_workflow(
    gh: Any,
    policy: ChannelPolicy,
    head_sha: str,
) -> None:
    """Bootstrap fah-verify-1: workflow_dispatch meta-review.yml напрямую.

    Legacy ``repository_dispatch`` в этом канале ложным образом оценивается
    старым kernel-bridge, поэтому frozen bootstrap-канал запускает reviewer
    workflow явно, с ref=policy.head_ref и теми же manual-channel inputs.
    GitHub workflow inputs — строки; API отвергает нестроковые значения.
    """
    inputs: dict[str, str] = {
        "repo": policy.repository,
        "pr": str(policy.pr),
        "head_sha": head_sha,
        "mode": "manual-channel",
        "channel_id": policy.channel_id,
    }
    if policy.issue is not None and policy.issue_repo is not None:
        inputs["issue_repo"] = policy.issue_repo
        inputs["issue_number"] = str(policy.issue)
    payload = {"ref": policy.head_ref, "inputs": inputs}
    path = (
        f"/repos/{VERIFY_REPO}/actions/workflows/"
        f"{BOOTSTRAP_WORKFLOW}/dispatches"
    )
    try:
        gh.post(path, payload)
    except GitHubError as exc:
        raise ManualDevMergeError(
            f"workflow dispatch manual-channel meta-review в {VERIFY_REPO} "
            f"({BOOTSTRAP_WORKFLOW}@{policy.head_ref}) не удался "
            f"(GitHub {exc.status}) — merge запрещён"
        ) from exc
    except Exception as exc:  # noqa: BLE001 — transport error also fail-closed
        raise ManualDevMergeError(
            f"workflow dispatch manual-channel meta-review в {VERIFY_REPO} "
            f"({BOOTSTRAP_WORKFLOW}@{policy.head_ref}) не удался "
            f"({type(exc).__name__}: {str(exc)[:200]}) — merge запрещён"
        ) from exc


def dispatch_meta_review(
    gh: Any,
    policy: ChannelPolicy,
    head_sha: str,
) -> None:
    """Отправить manual-channel payload в fah-verify с issue-контекстом."""
    if policy.channel_id == BOOTSTRAP_CHANNEL_ID:
        _dispatch_bootstrap_workflow(gh, policy, head_sha)
        return
    client_payload: dict[str, Any] = {
        "repo": policy.repository,
        "pr": policy.pr,
        "head_sha": head_sha,
        "mode": "manual-channel",
        "channel_id": policy.channel_id,
    }
    # Пустой issue_number=0 в repository_dispatch нельзя отправлять: workflow
    # reviewer'а трактует непустую строку "0" как неполный issue-контекст.
    # Для канала без issue оба поля просто отсутствуют.
    if policy.issue is not None and policy.issue_repo is not None:
        client_payload["issue_repo"] = policy.issue_repo
        client_payload["issue_number"] = policy.issue
    payload = {
        "event_type": REVIEW_CHECK_NAME,
        "client_payload": client_payload,
    }
    try:
        gh.post(f"/repos/{VERIFY_REPO}/dispatches", payload)
    except GitHubError as exc:
        raise ManualDevMergeError(
            f"dispatch manual-channel meta-review в {VERIFY_REPO} не удался "
            f"(GitHub {exc.status}) — merge запрещён"
        ) from exc
    except Exception as exc:  # noqa: BLE001 — transport error also fail-closed
        raise ManualDevMergeError(
            f"dispatch manual-channel meta-review в {VERIFY_REPO} не удался "
            f"({type(exc).__name__}: {str(exc)[:200]}) — merge запрещён"
        ) from exc


def wait_for_fresh_review(
    gh: Any,
    policy: ChannelPolicy,
    head_sha: str,
    *,
    reviewer_app_id: int,
    baseline_ids: set[int],
    timeout: float,
    poll: float,
) -> tuple[bool, str, dict[str, Any] | None]:
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        runs = list_check_runs(
            gh, policy.repository, head_sha, REVIEW_CHECK_NAME
        )
        ok, reason, run = review_verdict(
            runs, head_sha, reviewer_app_id, baseline_ids
        )
        if ok:
            return True, reason, run
        if run is not None and str(run.get("status") or "") == "completed":
            return False, reason, run
        if time.monotonic() >= deadline:
            return False, f"таймаут ожидания fresh meta-review: {reason}", run
        time.sleep(max(0.01, poll))


# --------------------------------------------------------------------- merge
def merge_manual_dev_pr(
    gh: Any,
    policy: ChannelPolicy,
    expected_head_sha: str,
    *,
    reviewer_app_id: int,
    manage_app_id: int,
    pause_value: str | None,
    review_wait_seconds: float = DEFAULT_REVIEW_WAIT_SECONDS,
    poll_interval: float = DEFAULT_POLL_SECONDS,
) -> dict[str, Any]:
    """Выполнить полный fail-closed manual-channel merge."""
    if not policy.enabled:
        raise ManualDevMergeError(
            f"channel {policy.channel_id!r} disabled — merge запрещён"
        )
    if reviewer_app_id <= 0 or manage_app_id <= 0:
        raise ManualDevMergeError(
            "reviewer/manage App IDs обязательны и должны быть положительными"
        )
    if reviewer_app_id == manage_app_id:
        raise ManualDevMergeError(
            "REVIEWER_APP_ID не должен совпадать с MANAGE_APP_ID"
        )

    result: dict[str, Any] = {
        "mode": "manual-dev-merge",
        "channel_id": policy.channel_id,
        "repo": policy.repository,
        "pr": policy.pr,
        "expected_head_sha": expected_head_sha,
        "merged": False,
        "paused": False,
    }

    # Initial scope/snapshot.  `blocked` is expected here because the fresh
    # meta-review has not been dispatched yet; it never permits merge by itself.
    pr = get_pr(gh, policy)
    head_sha, base_sha = validate_pr(
        pr, policy, expected_head_sha, allow_blocked=True
    )
    validate_pr_context(pr, policy)
    result["head_sha"] = head_sha
    result["base_sha"] = base_sha
    result["base_ref"] = policy.base_ref
    result["head_ref"] = policy.head_ref

    paused, pause_source = pause_state(
        gh, policy, explicit_value=pause_value
    )
    result["pause_source"] = pause_source
    result["paused"] = paused
    if paused:
        raise ManualDevMergeError(f"pause включён: {pause_source}")

    entries = get_pr_files(gh, policy, pr)
    names = check_file_entries(entries)
    check_path_policy(names, policy)
    result["files"] = names

    native = native_check_verdict(
        gh,
        policy,
        head_sha,
        reviewer_app_id=reviewer_app_id,
        manage_app_id=manage_app_id,
    )
    result["native_checks"] = native

    # Baseline IDs make an old successful verdict unusable.
    baseline_runs = list_check_runs(
        gh, policy.repository, head_sha, REVIEW_CHECK_NAME
    )
    baseline_ids = {
        _run_id(run)
        for run in baseline_runs
        if str(run.get("head_sha") or "") == head_sha
    }
    result["baseline_review_ids"] = sorted(baseline_ids)

    dispatch_meta_review(gh, policy, head_sha)
    result["meta_review_dispatched"] = True

    ok, reason, review_run = wait_for_fresh_review(
        gh,
        policy,
        head_sha,
        reviewer_app_id=reviewer_app_id,
        baseline_ids=baseline_ids,
        timeout=review_wait_seconds,
        poll=poll_interval,
    )
    result["review"] = reason
    if not ok:
        raise ManualDevMergeError(reason)
    result["review_run_id"] = _run_id(review_run or {})

    # TOCTOU pass: re-read every mutable gate immediately before merge.
    final_pr = get_pr(gh, policy)
    final_sha, final_base_sha = validate_pr(final_pr, policy, expected_head_sha)
    validate_pr_context(final_pr, policy)
    if final_sha != head_sha:
        raise ManualDevMergeError("head SHA изменился во время review")
    if final_base_sha != base_sha:
        raise ManualDevMergeError("base SHA изменился во время review")
    final_entries = get_pr_files(gh, policy, final_pr)
    final_names = check_file_entries(final_entries)
    check_path_policy(final_names, policy)
    if final_names != names:
        raise ManualDevMergeError("состав/paths PR изменились во время review")
    result["files"] = final_names

    paused_final, pause_source_final = pause_state(
        gh, policy, explicit_value=pause_value
    )
    result["pause_source"] = pause_source_final
    result["paused"] = paused_final
    if paused_final:
        raise ManualDevMergeError(
            f"pause включился перед merge: {pause_source_final}"
        )

    native_final = native_check_verdict(
        gh,
        policy,
        final_sha,
        reviewer_app_id=reviewer_app_id,
        manage_app_id=manage_app_id,
    )
    result["native_checks"] = native_final

    final_runs = list_check_runs(
        gh, policy.repository, final_sha, REVIEW_CHECK_NAME
    )
    review_ok, review_reason, final_review = review_verdict(
        final_runs, final_sha, reviewer_app_id, baseline_ids
    )
    result["review"] = review_reason
    if not review_ok:
        raise ManualDevMergeError(
            f"fresh meta-review перестал быть валидным перед merge: {review_reason}"
        )
    result["review_run_id"] = _run_id(final_review or {})

    payload = {
        "sha": expected_head_sha,
        "merge_method": "squash",
        "commit_title": f"Merge {policy.channel_id} PR #{policy.pr}",
        "commit_message": (
            f"Trusted manual-channel merge: {policy.channel_id}\n"
            f"PR: {policy.repository}#{policy.pr}\n"
            f"Head SHA: {expected_head_sha}"
        ),
    }
    try:
        data = gh.put(
            f"/repos/{policy.repository}/pulls/{policy.pr}/merge", payload
        ) or {}
    except GitHubError as exc:
        raise ManualDevMergeError(
            f"GitHub merge отклонил PR ({exc.status}): {exc.body[:300]}"
        ) from exc
    if not isinstance(data, dict):
        raise ManualDevMergeError("GitHub вернул неожиданный payload merge")
    result["merged"] = bool(data.get("merged"))
    result["merge_sha"] = data.get("sha")
    result["merge_message"] = data.get("message")
    if not result["merged"]:
        raise ManualDevMergeError(
            f"GitHub не слил PR: {data.get('message') or 'unknown reason'}"
        )
    result["reason"] = "manual-channel PR merged after all fail-closed gates"
    return result


# ----------------------------------------------------------------------- main
def _parse_app_id(raw: str | None, *, flag: str) -> int:
    text = str(raw or "").strip()
    if not text:
        raise ManualDevMergeError(f"{flag} обязателен")
    try:
        value = int(text, 10)
    except ValueError as exc:
        raise ManualDevMergeError(f"{flag}: не число: {raw!r}") from exc
    if value <= 0:
        raise ManualDevMergeError(f"{flag}: должен быть положительным App ID")
    return value


def _write_result(path: str, result: dict[str, Any]) -> None:
    if not path:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--channel-id", required=True, help="id из frozen policy")
    parser.add_argument(
        "--expected-head-sha", required=True, help="exact 40-char head SHA PR"
    )
    parser.add_argument("--manifest", default=str(DEFAULT_MANIFEST))
    parser.add_argument(
        "--reviewer-app-id", default="", help="числовой ID App независимого reviewer"
    )
    parser.add_argument(
        "--manage-app-id", default="", help="числовой ID App доверенного merger"
    )
    parser.add_argument(
        "--pause-value",
        default=None,
        help=f"trusted repo variable {PAUSE_VARIABLE} (true/false)",
    )
    parser.add_argument(
        "--review-wait-seconds",
        type=float,
        default=DEFAULT_REVIEW_WAIT_SECONDS,
    )
    parser.add_argument("--poll-interval", type=float, default=DEFAULT_POLL_SECONDS)
    parser.add_argument("--out", default="", help="JSON result path")
    args = parser.parse_args(argv)

    result: dict[str, Any] = {
        "mode": "manual-dev-merge",
        "channel_id": args.channel_id,
        "expected_head_sha": args.expected_head_sha,
        "merged": False,
        "paused": False,
    }
    try:
        policies = load_policy(Path(args.manifest))
        policy = get_channel(policies, args.channel_id)
        result.update(
            {
                "repo": policy.repository,
                "pr": policy.pr,
                "head_sha": args.expected_head_sha
                if SHA_RE.fullmatch(args.expected_head_sha)
                else "",
            }
        )
        reviewer_app_id = _parse_app_id(
            args.reviewer_app_id, flag="--reviewer-app-id"
        )
        manage_app_id = _parse_app_id(args.manage_app_id, flag="--manage-app-id")
        if reviewer_app_id == manage_app_id:
            raise ManualDevMergeError(
                "--reviewer-app-id совпадает с --manage-app-id"
            )
        token = os.environ.get("GH_TOKEN", "").strip()
        if not token:
            raise ManualDevMergeError("GH_TOKEN не задан")
        gh = GitHub(token=token)
        result = merge_manual_dev_pr(
            gh,
            policy,
            args.expected_head_sha,
            reviewer_app_id=reviewer_app_id,
            manage_app_id=manage_app_id,
            pause_value=args.pause_value,
            review_wait_seconds=args.review_wait_seconds,
            poll_interval=args.poll_interval,
        )
    except ManualDevMergeError as exc:
        result["merged"] = False
        result["reason"] = str(exc)
        print(f"manual_dev_merge: {exc}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 — unexpected error is also fail-closed
        result["merged"] = False
        result["reason"] = f"{type(exc).__name__}: {str(exc)[:400]}"
        print(f"manual_dev_merge: ошибка: {result['reason']}", file=sys.stderr)

    _write_result(args.out, result)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("merged") else 1


if __name__ == "__main__":
    raise SystemExit(main())
