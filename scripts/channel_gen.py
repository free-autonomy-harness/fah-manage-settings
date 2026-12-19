#!/usr/bin/env python3
"""Read-only аудит и проверка manual-dev каналов (PR1).

Команды PR1:

``scan``
    Открытые PR инфраструктурных репо → кандидаты в каналы: точные
    ``allowed_paths`` из Files API, native checks на head SHA и ровно один
    вердикт (candidate/existing/stacked/draft/missing-native/...).

``check``
    Манифест ``manual-dev-channels.yml`` (+ guard-тест) против live GitHub:
    дубли, enabled-on-merged/closed, head/base drift, exact Files API,
    native checks, backlog-маркеры, mergeable state.  ``--offline`` оставляет
    только статический анализ (схема, дубли, guard-множества).

Скрипт никогда не пишет файлы и не делает мутирующих GitHub-запросов: только
GET через ``scripts/gh.py::GitHub.get`` (проверяется тестом).  Мутирующие
команды (``add``/``cleanup``/``self``) появятся в следующих PR; здесь они
отвечают явной ошибкой «not in PR1».
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.parse
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from gh import GitHub, GitHubError  # noqa: E402
from manual_dev_merge import (  # noqa: E402
    ChannelPolicy,
    ManualDevMergeError,
    load_policy,
)

OWNER = "free-autonomy-harness"
CORE_REPO = f"{OWNER}/fah-core"
DEFAULT_MANIFEST = ROOT / "manual-dev-channels.yml"
DEFAULT_GUARD_TEST = ROOT / "tests" / "test_manual_dev_merge.py"

ID_GUARD_TEST = "test_required_channels_and_frozen_policy_are_exact"
ENABLED_GUARD_TEST = "test_enabled_channels_are_exactly_the_current_open_wave"

MAX_PAGES = 50
PER_PAGE = 100

# Native checks по repo-конвенции (§4.1 спеки).  Неизвестный repo без
# --native-check = fail-closed ошибка, а не догадка.
NATIVE_CHECKS: dict[str, tuple[str, ...]] = {
    f"{OWNER}/fah-core": ("test",),
    f"{OWNER}/fah-manage-settings": ("test",),
    f"{OWNER}/fah-work": ("test",),
    f"{OWNER}/fah-console": ("test",),
    f"{OWNER}/fah-connection": ("test",),
    f"{OWNER}/fah-shell": ("unit", "parity"),
    f"{OWNER}/fah-docs": ("docs",),
    f"{OWNER}/fah-verify": ("test", "verify"),
    f"{OWNER}/dev-oauth": ("test",),
}
DEFAULT_REPOS: tuple[str, ...] = tuple(NATIVE_CHECKS)

BLOCK_ID_RE = re.compile(r"^  ([^:#\s][^:#]*):\s*$")
ENABLED_LINE_RE = re.compile(r"^    enabled:\s*(true|false)\s*$")
BACKLOG_MARKER_RE = re.compile(r"#\s*enabled-on-merged:\s*(.*)$")
VERIFIED_HEAD_RE = re.compile(r"Verified head\s+([0-9a-f]{7,40})")
QUOTED_RE = re.compile(r'"([^"]+)"')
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
        }


@dataclass(frozen=True)
class Finding:
    """Одна находка check: код, канал и человекочитаемая деталь."""

    code: str
    channel: str
    detail: str
    severity: str = ""

    @property
    def base_severity(self) -> str:
        if self.severity:
            return self.severity
        return "error" if self.code.startswith("E-") else "warn"

    def effective_severity(self, strict: bool) -> str:
        if self.base_severity == "error":
            return "error"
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


# ---------------------------------------------------------------- channel ids
def channel_slug(repo: str) -> str:
    """``fah-core`` → ``core``; остальные репо — собственное имя."""
    if repo == CORE_REPO:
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
            self.text = self.path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ChannelGenError(f"cannot read manifest {self.path}: {exc}") from exc
        self.lines = self.text.splitlines()
        self.blocks = self._parse_blocks()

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
        return load_policy(self.path)

    def lenient_channels(self) -> dict[str, dict[str, Any]]:
        """YAML без strict schema: для scan/duplicates, даже если schema битая."""
        try:
            raw = yaml.safe_load(self.text)
        except yaml.YAMLError:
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


# ------------------------------------------------------------------ guard test
class GuardTest:
    """Guard-множества из tests/test_manual_dev_merge.py (только чтение)."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        try:
            self.text = self.path.read_text(encoding="utf-8")
        except OSError:
            self.text = None

    @property
    def exists(self) -> bool:
        return self.text is not None

    def _function_body(self, name: str) -> str | None:
        if self.text is None:
            return None
        match = re.search(
            rf"^(\s*)def {re.escape(name)}\(", self.text, re.MULTILINE
        )
        if not match:
            return None
        indent = match.group(1)
        start = match.end()
        following = re.search(
            rf"^{indent}(?:def |class )", self.text[start:], re.MULTILINE
        )
        end = start + following.start() if following else len(self.text)
        return self.text[start:end]

    def literal_ids(self, name: str) -> set[str] | None:
        """Id из самого большого ``{...}``-литерала функции (без AST-unparse)."""
        body = self._function_body(name)
        if body is None:
            return None
        # Комментарии не участвуют в балансе скобок и не дают ложных id.
        body = "\n".join(line.split("#", 1)[0] for line in body.splitlines())
        best: str | None = None
        depth = 0
        group_start: int | None = None
        for index, char in enumerate(body):
            if char == "{":
                if depth == 0:
                    group_start = index
                depth += 1
            elif char == "}" and depth > 0:
                depth -= 1
                if depth == 0 and group_start is not None:
                    group = body[group_start : index + 1]
                    if best is None or len(QUOTED_RE.findall(group)) > len(
                        QUOTED_RE.findall(best)
                    ):
                        best = group
                    group_start = None
        if best is None:
            return None
        # Пустой литерал — легитимное значение (например, все каналы disabled):
        # set() != None и не должен превращаться в «cannot parse».
        return set(QUOTED_RE.findall(best))


# ------------------------------------------------------------------ generator
def _duplicate_finding(
    kind: str,
    lenient: dict[str, dict[str, Any]],
    ids: list[str],
    detail: str,
) -> Finding:
    """Дубликат repo+PR / repo+head: error либо warning для superseded-записи.

    ``policy_ref`` не может править существующие main-каналы, поэтому дрейф
    файлового набора PR оставляет старую запись и требует новой. Merger
    сравнивает ``allowed_paths`` с файлами PR точно: при разных наборах путей
    одновременно сматчиться может максимум одна запись, это не двусмысленность
    dispatch, а исторический дубль -- предупреждаем, а не блокируем CI.
    """
    path_sets: set[frozenset[str] | None] = set()
    for channel_id in ids:
        paths = lenient[channel_id].get("allowed_paths")
        if isinstance(paths, list) and all(isinstance(p, str) for p in paths):
            path_sets.add(frozenset(paths))
        else:
            path_sets.add(None)
    if None in path_sets or len(path_sets) <= 1:
        return Finding(f"E-DUP-{kind}", ids[0], detail)
    return Finding(
        f"W-DUP-{kind}",
        ids[0],
        detail
        + " (superseded record: allowed_paths differ; the merger matches the"
        " exact PR file set, so at most one can match)",
    )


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
        # Приоритет строго по спецификации §3.2.
        if existing is not None:
            verdict = "existing"
            detail = existing
        elif other_heads:
            verdict = "duplicate-head"
            detail = ",".join(sorted(other_heads))
        elif base_ref != "main":
            verdict = "stacked"
            detail = f"base={base_ref or 'missing'}"
        elif draft:
            verdict = "draft"
        elif failures:
            verdict = "missing-native"
            detail = ", ".join(failures)
        elif (
            mergeable is not True
            or mergeable_state in BLOCKED_MERGEABLE_STATES
            or state != "open"
        ):
            verdict = "not-mergeable"
            detail = f"mergeable={mergeable!r} state={mergeable_state}"
            if state != "open":
                detail += f" pr_state={state or 'missing'}"
        elif not has_issue and (not title.strip() or not body.strip()):
            verdict = "missing-context"
            detail = "empty PR title/body and no issue"
        else:
            verdict = "candidate"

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

        # E-DUP-ID: дубликат ключа в сыром тексте; PyYAML молча оставляет
        # последний, поэтому load_policy его не увидит.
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
                if pr.get("merged_at"):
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
                if marker is None:
                    findings.append(
                        Finding(
                            "E-ENABLED-MERGED",
                            channel_id,
                            f"PR {policy.repository}#{policy.pr} merged "
                            f"{merged_at}; disable or add backlog marker",
                        )
                    )
                else:
                    findings.append(
                        Finding(
                            "W-BACKLOG",
                            channel_id,
                            f"enabled-on-merged marker: {marker}",
                        )
                    )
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
    suffix = " (--strict: warnings are errors)" if result.strict else ""
    lines.append(f"check: {counts['error']} error(s), {counts['warn']} warning(s){suffix}")
    return "\n".join(lines)


# ----------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only аудит/проверка manual-dev каналов (PR1: scan/check)."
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
        "--write", action="store_true", help="не поддерживается в PR1 (read-only)"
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


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command in ("add", "cleanup", "self"):
            raise ChannelGenError(
                f"{args.command!r} is not in PR1 (read-only MVP: scan/check)"
            )
        manifest = PolicyManifest(args.manifest)
        guard = GuardTest(args.guard_test)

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
