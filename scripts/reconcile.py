#!/usr/bin/env python3
"""Reconcile GitHub Actions variables declared in harness.yml.

PR2: plan / apply / verify + drift report for the variables layer
(spec: HARNESS_YML.md v1.1 §7 reconcile, §8 drift).

Инварианты:
- значения переменных никогда не логируются: только имя, scope, репо,
  класс, причина и hash значения;
- state читается один раз; перед каждым DELETE/PATCH — повторный GET (CAS);
- upsert целевого scope идёт первым, read-back проверяет результат, и только
  потом удаляется source-копия (create-then-delete);
- org scope пробуется только при наличии org-записей: `/orgs` 404 (user
  account) = SKIP, 403 = BLOCKED; silent fallback org -> repo запрещён;
- runtime-denylist имена не создаются, не меняются и не удаляются; их
  присутствие в реальном состоянии = NOISE;
- apply разрешён только на default branch по dispatch/schedule, иначе
  validate-only;
- managed index `harness.lock.yml` (§11 вопрос 2) фиксирует, какие копии
  переменных принадлежат харнесу: только по нему выполняется repo -> repo
  переход (§7.6) — upsert всех целевых копий, read-back, затем CAS-delete
  источника; без lock копия в другом репо = UNMANAGED (reason содержит
  «§11 Q2») и не удаляется; расхождение lock со значением копии =
  BLOCKED без удаления; `harness_schema` lock сверяется с версией
  harness.yml до любых API-вызовов, mismatch = CONFIG exit 1 в любом
  режиме; `state: absent` тоже удаляет lock-копии вне declared repos
  (CAS), а stale-записи (имя не в конфиге, scope mismatch) дают явный
  INFO без удаления; после DELETE обязателен read-back (404 = успех,
  200 = BLOCKED без повторного DELETE); переходы org <-> repo
  выполняются create/update-then-delete с read-back и CAS;
- R20 трактуется строго для repo-scope записей одной entry: если хотя бы
  один целевой репо недоступен, не пишется ни одна копия (all-or-nothing),
  иначе остаётся частичное состояние. Shadow-копии org-значения удаляются
  по каждому репо отдельно после CAS, недоступный потребитель просто
  сохраняет свою копию;
- selected ids нельзя подтвердить (403/404/5xx на
  `/variables/{name}/repositories`) -> BLOCKED, а не пустой набор: пустой
  набор означал бы ложное «ничего не выбрано».

CLI: python3 scripts/reconcile.py --config harness.yml [--owner O]
     [--plan|--apply|--verify] [--report-to owner/repo#N]
     [--json-out [PATH]]
     [--lock PATH]
     [--write-lock PATH [--prune]]
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import harness_config as hc  # noqa: E402
from gh import GitHub, GitHubError  # noqa: E402

# GitHub отдаёт максимум 30 Actions variables на страницу: большее значение
# молча режется, поэтому просим ровно 30 и ориентируемся на размер страницы.
PER_PAGE = 30
COMMENTS_PER_PAGE = 100
MAX_OBJECTS = 10_000
DEFAULT_BRANCH = "main"
DEFAULT_REF = f"refs/heads/{DEFAULT_BRANCH}"
ALLOWED_EVENTS = ("workflow_dispatch", "schedule")

MARKER_PREFIX = "<!-- harness-yml-drift:"
STALE_MARKER_PREFIX = "<!-- harness-yml-drift-stale:"

# Managed index (§11 Q2): что харнес реально считает своим в GitHub.
LOCK_FILENAME = "harness.lock.yml"
# harness.lock.yml — checkout/PR-derived файл: читаем bounded + no-follow;
# лимит выровнен с harness_config.MAX_FILE_BYTES (256 КиБ).
MAX_LOCK_FILE_BYTES = hc.MAX_FILE_BYTES
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
LOCK_VERSION = "1"
LOCK_TOP_KEYS = frozenset({"lock_version", "harness_schema", "variables"})
LOCK_ENTRY_KEYS = frozenset({"scope", "copies"})
LOCK_HASH_RE = re.compile(r"^[0-9a-f]{16}$")
# Ключ копии org-scope в copies: не может быть именем репо (не bare-name).
LOCK_ORG_COPY = "$org"


CLASSES = ("CONFIG", "DRIFT", "BLOCKED", "UNMANAGED", "NOISE", "SKIP", "INFO")
BLOCKING_CLASSES = frozenset({"CONFIG", "DRIFT", "BLOCKED"})

WRITE_METHODS = frozenset({"POST", "PATCH", "PUT", "DELETE"})


# ---------------------------------------------------------------------------
# Общие помощники
# ---------------------------------------------------------------------------


def is_runtime_name(name: str) -> bool:
    """Runtime-owned имя: один denylist из harness_config, без копий (§5)."""
    return name in hc.RUNTIME_DENYLIST or name.startswith(hc.RUNTIME_PREFIXES)


def hash_value(value: str | None) -> str | None:
    """Короткий hash значения для отчётов; само значение не печатается."""
    if value is None:
        return None
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _repo_path(owner: str, repo: str) -> str:
    return f"/repos/{owner}/{repo}/actions/variables"


def _org_path(owner: str) -> str:
    return f"/orgs/{owner}/actions/variables"


# ---------------------------------------------------------------------------
# Managed index (§11 Q2): harness.lock.yml
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LockEntry:
    """Одна запись managed index: где харнес владеет копиями и их hash.

    `copies` — per-copy формат: bare-имя репо -> sha256(value)[:16], плюс
    зарезервированный `$org` для единственной org-копии. У одной записи
    может быть несколько копий с РАЗНЫМИ hash: во время repo -> repo
    перехода источник ещё держит старое значение.
    """

    name: str
    scope: str  # repo | org
    copies: dict[str, str]  # репо (bare) или $org -> hash; значение не хранится


@dataclass(frozen=True)
class LockConfig:
    lock_version: str
    harness_schema: str  # версия схемы harness.yml, под которую снят lock
    variables: dict[str, LockEntry]


def parse_lock(document: Any, *, filename: str = LOCK_FILENAME) -> LockConfig:
    """Провалидировать разобранный harness.lock.yml (без сети).

    Lock — value-free индекс: имя, scope, bare-имена репо и hash значения.
    Никаких значений, alias'ов или runtime-имён в нём быть не может.
    """

    def fail(path: tuple[Any, ...], message: str) -> None:
        raise hc.ConfigError(path, message, filename=filename)

    if not isinstance(document, dict):
        fail((), "top-level must be a mapping")
    for key in document:
        if key not in LOCK_TOP_KEYS:
            fail(
                (key,),
                f"unknown key (allowed: {', '.join(sorted(LOCK_TOP_KEYS))})",
            )
    if "lock_version" not in document:
        fail(("lock_version",), "missing required key")
    lock_version = document["lock_version"]
    if lock_version != LOCK_VERSION:
        fail(("lock_version",), f'lock_version must be "{LOCK_VERSION}"')
    if "harness_schema" not in document:
        fail(("harness_schema",), "missing required key")
    harness_schema = document["harness_schema"]
    if not isinstance(harness_schema, str) or not harness_schema:
        fail(("harness_schema",), "must be a non-empty string")

    variables_raw = document.get("variables", {})
    if not isinstance(variables_raw, dict):
        fail(("variables",), "must be a mapping")
    if len(variables_raw) > hc.MAX_VARIABLES:
        fail(
            ("variables",),
            f"must declare at most {hc.MAX_VARIABLES} variables",
        )
    variables: dict[str, LockEntry] = {}
    seen: dict[str, str] = {}
    for name, entry_raw in variables_raw.items():
        path = ("variables", name)
        if (
            not isinstance(name, str)
            or len(name) > hc.MAX_NAME_LEN
            or not hc.NAME_RE.match(name)
        ):
            fail(path, "name must match ^[A-Z][A-Z0-9_]*$ (max 128 chars)")
        if is_runtime_name(name):
            fail(path, "runtime-owned name is forbidden in harness.lock.yml")
        folded = name.casefold()
        if folded in seen:
            fail(path, f"duplicate name (casefold) with {seen[folded]}")
        seen[folded] = name
        if not isinstance(entry_raw, dict):
            fail(path, "must be a mapping")
        for key in entry_raw:
            if key not in LOCK_ENTRY_KEYS:
                fail(
                    path + (key,),
                    f"unknown key (allowed: {', '.join(sorted(LOCK_ENTRY_KEYS))})",
                )
        for required in ("scope", "copies"):
            if required not in entry_raw:
                fail(path + (required,), "missing required key")
        scope = entry_raw["scope"]
        if scope not in hc.SCOPES:
            fail(path + ("scope",), "scope must be repo or org")
        copies_raw = entry_raw["copies"]
        if not isinstance(copies_raw, dict) or not copies_raw:
            fail(
                path + ("copies",),
                "must be a non-empty mapping of copy locus to hash",
            )
        copies: dict[str, str] = {}
        copy_seen: dict[str, str] = {}
        for locus, digest in copies_raw.items():
            item_path = path + ("copies", locus)
            if not isinstance(locus, str):
                fail(item_path, "copy key must be $org or a bare repository name")
            if locus != LOCK_ORG_COPY:
                if not hc.REPO_NAME_RE.match(locus) or locus in (".", ".."):
                    fail(
                        item_path,
                        "copy key must be $org or a bare repository name "
                        "^[A-Za-z0-9._-]{1,100}$",
                    )
                folded_copy = locus.casefold()
                if folded_copy in copy_seen:
                    fail(item_path, f"duplicate copy {locus!r}")
                copy_seen[folded_copy] = locus
            if not isinstance(digest, str) or not LOCK_HASH_RE.match(digest):
                fail(
                    item_path,
                    "must be a sha256[:16] hex digest "
                    "(16 lowercase hex chars)",
                )
            copies[locus] = digest
        variables[name] = LockEntry(
            name=name,
            scope=scope,
            copies=copies,
        )
    return LockConfig(
        lock_version=lock_version,
        harness_schema=harness_schema,
        variables=variables,
    )


def _read_lock_bytes(path: Path) -> bytes:
    """Прочитать harness.lock.yml без симлинков и с лимитом байт.

    lock — checkout/PR-derived файл; lstat + O_NOFOLLOW + fstat(S_ISREG),
    как в repo-паттерне bounded no-follow чтения. Превышение размера —
    hc.ConfigError (существующий error-path load_strict).
    """
    lst = os.lstat(path)
    if stat.S_ISLNK(lst.st_mode):
        raise OSError(errno.ELOOP, f"symlink rejected (fail-closed): {path}")
    try:
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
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
        if st.st_size > MAX_LOCK_FILE_BYTES:
            raise hc.ConfigError(
                (),
                f"file too large ({st.st_size} bytes > {MAX_LOCK_FILE_BYTES})",
                filename=path.name,
            )
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(MAX_LOCK_FILE_BYTES + 1)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(raw) > MAX_LOCK_FILE_BYTES:
        raise hc.ConfigError(
            (),
            f"file too large ({len(raw)} bytes > {MAX_LOCK_FILE_BYTES})",
            filename=path.name,
        )
    return raw


def load_lock(path: Path, *, required: bool = False) -> LockConfig | None:
    """Прочитать harness.lock.yml; отсутствие файла = нет индекса (не ошибка)."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        if required:
            raise hc.ConfigError(
                (), f"lock file not found: {path}", filename=str(path)
            )
        return None
    loaded = hc.load_strict(_read_lock_bytes(path), filename=path.name)
    return parse_lock(loaded.data, filename=path.name)


def render_lock(
    config: hc.HarnessConfig,
    existing: LockConfig | None = None,
    *,
    prune: bool = False,
) -> str:
    """Детерминированный harness.lock.yml из harness.yml (value-free).

    Без `prune` рендер МЕРЖИТ с существующим lock: declared-копии
    обновляются, extra/pending источники (например, старый репо во время
    repo -> repo перехода) сохраняются — иначе источник не будет удалён.
    `prune` — единственный способ выбросить записи: имена, которых больше
    нет в harness.yml, и копии вне declared repos. Исключение: копии
    `state: absent` записей prune не трогает — именно они авторизуют
    CAS-delete источника, поэтому уходят из lock только после удаления
    переменной (или ручной правки lock). Пишется оператором через обычный
    PR-цикл.
    """
    entries: dict[str, tuple[str, dict[str, str]]] = {}
    if existing is not None:
        for name, lock_entry in existing.variables.items():
            entries[name] = (lock_entry.scope, dict(lock_entry.copies))
    for name, entry in config.variables.items():
        previous = entries.get(name)
        copies = dict(previous[1]) if previous is not None else {}
        if entry.state == "absent":
            # absent не добавляет копий, но pending источники из lock
            # сохраняются: именно они авторизуют CAS-delete.
            if copies:
                entries[name] = (entry.scope, copies)
            else:
                entries.pop(name, None)
            continue
        assert entry.resolved_value is not None
        desired_hash = hash_value(entry.resolved_value)
        if prune:
            copies = {}
        for alias in entry.repos:
            copies[config.repos[alias].name] = desired_hash
        if entry.scope == "org":
            copies[LOCK_ORG_COPY] = desired_hash
        if copies:
            entries[name] = (entry.scope, copies)
        else:
            entries.pop(name, None)
    if prune:
        entries = {
            name: entry
            for name, entry in entries.items()
            if name in config.variables
        }
    lines = [
        "# harness.lock.yml - managed index of GitHub Actions variables owned",
        "# by reconcile (HARNESS_YML.md §11 Q2). Generated, not hand-edited:",
        "#",
        "#   python3 scripts/reconcile.py --config harness.yml \\",
        "#     --owner <owner> --write-lock harness.lock.yml",
        "#",
        "# --write-lock merges with the existing lock: declared copies are",
        "# refreshed, pending sources are kept; drop them only with --prune.",
        "# Value-free: only sha256[:16] hashes of resolved values. In a fork",
        "# values resolve with the fork owner, so regenerate the lock there too.",
        'lock_version: "1"',
        f'harness_schema: "{config.version}"',
    ]
    if not entries:
        lines.append("variables: {}")
        return "\n".join(lines) + "\n"
    lines.append("variables:")
    for name in sorted(entries):
        scope, copies = entries[name]
        lines.append(f"  {name}:")
        lines.append(f"    scope: {scope}")
        lines.append("    copies:")
        for locus in sorted(copies):
            lines.append(f'      "{locus}": "{copies[locus]}"')
    return "\n".join(lines) + "\n"


def write_lock_file(path: Path, text: str) -> None:
    """Атомарная запись lock: temp в том же каталоге + os.replace."""
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Модель результата
# ---------------------------------------------------------------------------


@dataclass
class Item:
    """Одна единица drift-отчёта. Никогда не хранит значение переменной."""

    name: str
    scope: str  # repo | org
    klass: str  # CONFIG | DRIFT | BLOCKED | UNMANAGED | NOISE | SKIP | INFO
    action: str  # create | update | noop | delete | blocked | shadow
    repo: str | None = None
    reason: str = ""
    value_hash: str | None = None


@dataclass
class TargetState:
    scope: str
    repo: str | None
    variables: dict[str, dict[str, Any]] = field(default_factory=dict)
    status: str = "ok"  # ok | skip | blocked
    reason: str = ""
    repo_id: int | None = None


@dataclass
class Op:
    kind: str  # upsert | delete
    target: TargetState
    name: str
    item: Item
    desired_value: str | None = None
    desired_visibility: str | None = None
    desired_selected_ids: frozenset[int] | None = None
    depends_on: tuple["Op", ...] = ()
    compare_selected: bool = False


@dataclass
class ReconcileResult:
    command: str  # plan | apply | verify
    items: list[Item] = field(default_factory=list)

    @property
    def counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in self.items:
            counts[item.klass] = counts.get(item.klass, 0) + 1
        return counts

    @property
    def blocking(self) -> bool:
        return any(item.klass in BLOCKING_CLASSES for item in self.items)

    def exit_code(self) -> int:
        if self.command == "plan":
            # plan — read-only предпросмотр для человека (спека §7.1).
            return 0
        return 1 if self.blocking else 0


class ReconcileError(RuntimeError):
    """Ошибка reconcile, которую отчёт показывает как BLOCKED (без traceback)."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class ReconcileLimitError(ReconcileError):
    """Пагинация превысила разумный cap объектов."""


class SelectedIdsUnavailable(ReconcileError):
    """Набор selected ids нельзя подтвердить (403/404/5xx)."""


# ---------------------------------------------------------------------------
# Reconcile
# ---------------------------------------------------------------------------


class Reconciler:
    def __init__(
        self,
        config: hc.HarnessConfig,
        api: Any,
        *,
        owner: str | None = None,
        lock: LockConfig | None = None,
    ) -> None:
        self.config = config
        self.api = api
        self.owner = owner or config.resolved_owner
        if lock is not None and lock.harness_schema != config.version:
            # Fail closed: lock снят под другую версию схемы harness.yml.
            # CLI проверяет это до создания клиента (CONFIG exit 1).
            raise hc.ConfigError(
                ("harness_schema",),
                "lock harness_schema "
                f"{lock.harness_schema!r} != harness.yml version "
                f"{config.version!r}",
                filename=LOCK_FILENAME,
            )
        self.lock = lock
        self.items: list[Item] = []
        self.repo_targets: dict[str, TargetState] = {}
        self.org_target: TargetState | None = None
        self.upserts: list[Op] = []
        self.deletes: list[Op] = []
        self.claimed: set[tuple[str, str, str]] = set()
        self.writes = 0

    # -- утилиты ---------------------------------------------------------

    def _add(
        self,
        name: str,
        scope: str,
        klass: str,
        action: str,
        *,
        repo: str | None = None,
        reason: str = "",
        value_hash: str | None = None,
    ) -> Item:
        item = Item(
            name=name,
            scope=scope,
            klass=klass,
            action=action,
            repo=repo,
            reason=reason,
            value_hash=value_hash,
        )
        self.items.append(item)
        return item

    def _claim(self, scope: str, repo: str | None, name: str) -> None:
        self.claimed.add((scope, repo or "", name))

    def _is_claimed(self, scope: str, repo: str | None, name: str) -> bool:
        return (scope, repo or "", name) in self.claimed

    def _paginate(self, path_base: str, key: str) -> list[dict[str, Any]]:
        """Все объекты списка: per_page=30 (GitHub cap) до неполной страницы."""
        separator = "&" if "?" in path_base else "?"
        out: list[dict[str, Any]] = []
        page = 1
        while True:
            data = (
                self.api.get(
                    f"{path_base}{separator}per_page={PER_PAGE}&page={page}"
                )
                or {}
            )
            batch = data.get(key) or []
            out.extend(batch)
            if len(out) > MAX_OBJECTS:
                raise ReconcileLimitError(
                    f"listing {path_base} exceeded {MAX_OBJECTS} objects"
                )
            total = data.get("total_count")
            if len(batch) < PER_PAGE:
                break
            if isinstance(total, int) and len(out) >= total:
                break
            page += 1
        return out

    # -- чтение состояния ------------------------------------------------

    def read_state(self) -> None:
        aliases: set[str] = set()
        for entry in self.config.variables.values():
            aliases.update(entry.repos)
            aliases.update(entry.selected_repos)
        if self.lock is not None:
            # Источники repo -> repo перехода и lock-копии absent-записей
            # могут быть больше не объявлены в entry.repos: их состояние
            # нужно прочитать для CAS-delete. Только для переменных, которые
            # действительно планируются: stale lock-записи не расширяют
            # сканируемый universe.
            for name, lock_entry in self.lock.variables.items():
                entry = self.config.variables.get(name)
                if (
                    entry is None
                    or entry.scope != "repo"
                    or lock_entry.scope != "repo"
                ):
                    continue
                for repo_name in lock_entry.copies:
                    if repo_name == LOCK_ORG_COPY:
                        continue
                    alias = self._alias_for_repo_name(repo_name)
                    if alias is not None:
                        aliases.add(alias)
        for alias in sorted(aliases):
            self._ensure_repo(alias)
        if self._has_org_entries():
            self._probe_org()

    def _alias_for_repo_name(self, name: str) -> str | None:
        """Alias реестра harness.yml по bare-имени репо (casefold)."""
        folded = name.casefold()
        for alias, entry in self.config.repos.items():
            if entry.name.casefold() == folded:
                return alias
        return None

    def _has_org_entries(self) -> bool:
        return any(
            entry.scope == "org" for entry in self.config.variables.values()
        )

    def _ensure_repo(self, alias: str) -> TargetState:
        existing = self.repo_targets.get(alias)
        if existing is not None:
            return existing
        name = self.config.repos[alias].name
        target = TargetState("repo", name)
        self.repo_targets[alias] = target
        try:
            repo = self.api.get(f"/repos/{self.owner}/{name}")
            target.repo_id = int((repo or {}).get("id") or 0) or None
        except GitHubError as exc:
            target.status = "blocked"
            target.reason = f"repository not visible ({exc.status})"
            return target
        try:
            variables = self._paginate(_repo_path(self.owner, name), "variables")
        except (GitHubError, ReconcileLimitError) as exc:
            target.status = "blocked"
            target.reason = f"cannot read repository variables ({_status_text(exc)})"
            return target
        target.variables = {var["name"]: dict(var) for var in variables}
        return target

    def _probe_org(self) -> None:
        target = TargetState("org", None)
        self.org_target = target
        try:
            self.api.get(f"/orgs/{self.owner}")
        except GitHubError as exc:
            if exc.status == 404:
                # owner — user account: организации объективно нет -> SKIP.
                target.status = "skip"
                target.reason = "owner is a user account; org scope skipped"
            else:
                # 403 и прочее: подтвердить org-scope нельзя -> BLOCKED,
                # никакого fallback на repo.
                target.status = "blocked"
                target.reason = f"org probe failed ({exc.status})"
            return
        # variables-probe выполняется только после 200 от /orgs.
        try:
            variables = self._paginate(_org_path(self.owner), "variables")
        except (GitHubError, ReconcileLimitError) as exc:
            target.status = "blocked"
            target.reason = f"org variables unavailable ({_status_text(exc)})"
            return
        target.variables = {var["name"]: dict(var) for var in variables}

    def _get_repo_var(self, repo: str, name: str) -> dict[str, Any] | None:
        try:
            return self.api.get(
                f"/repos/{self.owner}/{repo}/actions/variables/{name}"
            )
        except GitHubError as exc:
            if exc.status == 404:
                return None
            raise

    def _get_org_var(self, name: str) -> dict[str, Any] | None:
        try:
            return self.api.get(f"/orgs/{self.owner}/actions/variables/{name}")
        except GitHubError as exc:
            if exc.status == 404:
                return None
            raise

    def _get_org_selected_ids(self, name: str) -> frozenset[int]:
        try:
            repositories = self._paginate(
                f"/orgs/{self.owner}/actions/variables/{name}/repositories",
                "repositories",
            )
        except GitHubError as exc:
            # 404/403/5xx: подтвердить набор нельзя. Пустой набор был бы
            # ложным «ничего не выбрано» (404 для не-selected мы не читаем).
            raise SelectedIdsUnavailable(
                f"selected repositories unavailable ({exc.status})",
                status=exc.status,
            ) from exc
        return frozenset(int(repo["id"]) for repo in repositories)

    def _snapshot_org(
        self, name: str, var: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        if var is None:
            return None
        # selected ids читаются только для реально selected переменной:
        # для all/private набора нет, и 404 от /repositories там не ошибка.
        if var.get("visibility") == "selected" and "selected_ids" not in var:
            var["selected_ids"] = self._get_org_selected_ids(name)
        return var

    def _get_single(
        self, target: TargetState, name: str
    ) -> dict[str, Any] | None:
        if target.scope == "repo":
            assert target.repo is not None
            return self._get_repo_var(target.repo, name)
        var = self._get_org_var(name)
        if var is not None and var.get("visibility") == "selected":
            var["selected_ids"] = self._get_org_selected_ids(name)
        return var

    def _resolve_selected_ids(
        self, entry: hc.VariableEntry
    ) -> tuple[frozenset[int] | None, list[str]]:
        ids: set[int] = set()
        missing: list[str] = []
        for alias in entry.selected_repos:
            target = self.repo_targets.get(alias) or self._ensure_repo(alias)
            if target.status != "ok" or target.repo_id is None:
                missing.append(alias)
            else:
                ids.add(target.repo_id)
        return frozenset(ids), missing

    # -- планирование ----------------------------------------------------

    def build(self) -> None:
        # harness_schema уже сверен с config.version до API (CONFIG exit 1);
        # Reconciler не принимает lock другой схемы (fail closed в __init__).
        self.read_state()
        self._report_stale_lock()
        for name, entry in self.config.variables.items():
            if is_runtime_name(name):
                # Defense-in-depth: валидатор такое имя уже отверг бы.
                self._add(
                    name,
                    entry.scope,
                    "BLOCKED",
                    "blocked",
                    reason="runtime-owned name; never managed",
                )
                continue
            if entry.state == "absent":
                self._plan_absent(name, entry)
            else:
                self._plan_present(name, entry)
        self._scan_unmanaged()

    def _report_stale_lock(self) -> None:
        """Явный INFO по stale-записям lock: ничего не удаляем молча (§11 Q2)."""
        if self.lock is None:
            return
        for name, lock_entry in sorted(self.lock.variables.items()):
            entry = self.config.variables.get(name)
            if entry is None:
                self._add(
                    name,
                    lock_entry.scope,
                    "INFO",
                    "noop",
                    reason=(
                        "stale harness.lock.yml entry: name not declared in "
                        "harness.yml; not deleted"
                    ),
                )
                continue
            if lock_entry.scope != entry.scope:
                self._add(
                    name,
                    entry.scope,
                    "INFO",
                    "noop",
                    reason=(
                        f"harness.lock.yml scope {lock_entry.scope} != "
                        f"harness.yml scope {entry.scope}; lock ignored for "
                        "this variable"
                    ),
                )
                continue
            if entry.scope == "repo":
                for locus in lock_entry.copies:
                    if locus == LOCK_ORG_COPY:
                        self._add(
                            name,
                            "repo",
                            "INFO",
                            "noop",
                            reason=(
                                "harness.lock.yml org copy for repo-scope "
                                "variable; not deleted"
                            ),
                        )
            else:
                for locus in lock_entry.copies:
                    if locus != LOCK_ORG_COPY:
                        self._add(
                            name,
                            "org",
                            "INFO",
                            "noop",
                            repo=locus,
                            reason=(
                                "harness.lock.yml repo copy for org-scope "
                                "variable; lock does not authorize delete"
                            ),
                        )

    def _plan_present(self, name: str, entry: hc.VariableEntry) -> None:
        if entry.scope == "org":
            self._plan_org_present(name, entry)
        else:
            self._plan_repo_present(name, entry)

    def _plan_org_present(self, name: str, entry: hc.VariableEntry) -> None:
        target = self.org_target
        assert target is not None
        self._claim("org", None, name)
        value_hash = hash_value(entry.resolved_value)
        org_op: Op | None = None
        org_ok = False

        if target.status == "skip":
            self._add(
                name, "org", "SKIP", "noop", reason=target.reason,
                value_hash=value_hash,
            )
        elif target.status == "blocked":
            self._add(
                name, "org", "BLOCKED", "blocked", reason=target.reason,
                value_hash=value_hash,
            )
        else:
            observed = target.variables.get(name)
            observed_hash = (
                hash_value(observed.get("value")) if observed is not None else None
            )
            current: dict[str, Any] | None = None
            snapshot_error = ""
            try:
                current = self._snapshot_org(name, observed)
            except ReconcileError as exc:
                snapshot_error = str(exc)
                self._add(
                    name,
                    "org",
                    "BLOCKED",
                    "blocked",
                    reason=f"cannot confirm selected repositories: {exc}",
                    value_hash=observed_hash,
                )
            desired_ids: frozenset[int] | None = None
            blocked_reason = ""
            if not snapshot_error:
                if entry.visibility == "selected":
                    desired_ids, missing = self._resolve_selected_ids(entry)
                    if missing:
                        blocked_reason = (
                            "selected repository not visible: "
                            + ", ".join(missing)
                        )
                if blocked_reason:
                    self._add(
                        name, "org", "BLOCKED", "blocked",
                        reason=blocked_reason, value_hash=value_hash,
                    )
                elif current is None:
                    item = self._add(
                        name, "org", "DRIFT", "create",
                        reason="missing", value_hash=value_hash,
                    )
                    org_op = Op(
                        "upsert",
                        target,
                        name,
                        item,
                        desired_value=entry.resolved_value,
                        desired_visibility=entry.visibility,
                        desired_selected_ids=desired_ids,
                    )
                    self.upserts.append(org_op)
                else:
                    matches = current.get("value") == entry.resolved_value and (
                        current.get("visibility") == entry.visibility
                    )
                    if matches and desired_ids is not None:
                        matches = (
                            frozenset(current.get("selected_ids") or ())
                            == desired_ids
                        )
                    if matches:
                        self._add(
                            name, "org", "SKIP", "noop",
                            reason="already desired", value_hash=value_hash,
                        )
                        org_ok = True
                    else:
                        item = self._add(
                            name, "org", "DRIFT", "update",
                            reason="value/visibility/selected differ",
                            value_hash=observed_hash,
                        )
                        org_op = Op(
                            "upsert",
                            target,
                            name,
                            item,
                            desired_value=entry.resolved_value,
                            desired_visibility=entry.visibility,
                            desired_selected_ids=desired_ids,
                            compare_selected=entry.visibility == "selected",
                        )
                        self.upserts.append(org_op)

        # Репо-потребители: repo-копия того же имени shadow'ит org-значение.
        for alias in entry.repos:
            repo_target = self.repo_targets[alias]
            if repo_target.status != "ok":
                self._add(
                    name,
                    "repo",
                    "BLOCKED",
                    "blocked",
                    repo=repo_target.repo,
                    reason=repo_target.reason,
                    value_hash=value_hash,
                )
                continue
            current_repo = repo_target.variables.get(name)
            if current_repo is None:
                continue
            self._claim("repo", repo_target.repo, name)
            if org_op is not None:
                item = self._add(
                    name,
                    "repo",
                    "DRIFT",
                    "delete",
                    repo=repo_target.repo,
                    reason="shadowing copy; delete after org read-back",
                    value_hash=hash_value(current_repo.get("value")),
                )
                self.deletes.append(
                    Op(
                        "delete",
                        repo_target,
                        name,
                        item,
                        depends_on=(org_op,),
                    )
                )
            elif org_ok:
                item = self._add(
                    name,
                    "repo",
                    "DRIFT",
                    "delete",
                    repo=repo_target.repo,
                    reason="shadowing copy; org already desired",
                    value_hash=hash_value(current_repo.get("value")),
                )
                self.deletes.append(Op("delete", repo_target, name, item))
            else:
                self._add(
                    name,
                    "repo",
                    "UNMANAGED",
                    "shadow",
                    repo=repo_target.repo,
                    reason="repo copy of org-declared name; org scope unavailable",
                    value_hash=hash_value(current_repo.get("value")),
                )

    def _plan_repo_present(self, name: str, entry: hc.VariableEntry) -> None:
        desired_hash = hash_value(entry.resolved_value)
        targets = [(alias, self.repo_targets[alias]) for alias in entry.repos]
        blocked_targets = [
            target for _alias, target in targets if target.status != "ok"
        ]
        # R20 строго: при недоступном целевом репо не пишем ни одной копии
        # (all-or-nothing), иначе остаётся частичное состояние.
        partial_refused = bool(blocked_targets)
        blocked_names = ", ".join(t.repo or "?" for t in blocked_targets)
        targets_ok = not partial_refused
        upsert_ops: list[Op] = []
        for _alias, target in targets:
            self._claim("repo", target.repo, name)
            if target.status != "ok":
                self._add(
                    name, "repo", "BLOCKED", "blocked", repo=target.repo,
                    reason=target.reason, value_hash=desired_hash,
                )
                continue
            current = target.variables.get(name)
            if current is not None and current.get("value") == entry.resolved_value:
                self._add(
                    name, "repo", "SKIP", "noop", repo=target.repo,
                    reason="already desired", value_hash=desired_hash,
                )
            elif partial_refused:
                self._add(
                    name, "repo", "BLOCKED", "blocked", repo=target.repo,
                    reason=(
                        "write refused: target set incomplete "
                        f"({blocked_names})"
                    ),
                    value_hash=(
                        hash_value(current.get("value"))
                        if current is not None
                        else desired_hash
                    ),
                )
            elif current is None:
                item = self._add(
                    name, "repo", "DRIFT", "create", repo=target.repo,
                    reason="missing", value_hash=desired_hash,
                )
                op = Op(
                    "upsert",
                    target,
                    name,
                    item,
                    desired_value=entry.resolved_value,
                )
                self.upserts.append(op)
                upsert_ops.append(op)
            else:
                item = self._add(
                    name, "repo", "DRIFT", "update", repo=target.repo,
                    reason="value differs",
                    value_hash=hash_value(current.get("value")),
                )
                op = Op(
                    "upsert",
                    target,
                    name,
                    item,
                    desired_value=entry.resolved_value,
                )
                self.upserts.append(op)
                upsert_ops.append(op)

        # org -> repo: org-копия удаляется только после read-back всех
        # потребителей repo.
        org_target = self.org_target
        if org_target is not None and org_target.status == "ok":
            observed_org = org_target.variables.get(name)
            try:
                current_org = self._snapshot_org(name, observed_org)
            except ReconcileError as exc:
                current_org = None
                self._add(
                    name,
                    "org",
                    "BLOCKED",
                    "blocked",
                    reason=f"source copy unreadable: {exc}",
                    value_hash=(
                        hash_value(observed_org.get("value"))
                        if observed_org is not None
                        else None
                    ),
                )
            if current_org is not None:
                self._claim("org", None, name)
                if targets_ok:
                    item = self._add(
                        name, "org", "DRIFT", "delete",
                        reason="org source; delete after repo read-back",
                        value_hash=hash_value(current_org.get("value")),
                    )
                    self.deletes.append(
                        Op(
                            "delete",
                            org_target,
                            name,
                            item,
                            depends_on=tuple(upsert_ops),
                            compare_selected=True,
                        )
                    )
                else:
                    self._add(
                        name,
                        "org",
                        "UNMANAGED",
                        "shadow",
                        reason="org copy; repo target not verified",
                        value_hash=hash_value(current_org.get("value")),
                    )

        self._plan_lock_sources(
            name, entry, upsert_ops, targets_ok=targets_ok
        )

    def _plan_lock_sources(
        self,
        name: str,
        entry: hc.VariableEntry,
        upsert_ops: list[Op],
        *,
        targets_ok: bool,
    ) -> None:
        """repo -> repo переход по managed index (§7.6, §11 Q2).

        Lock разрешает удалить копию источника только если она всё ещё
        совпадает с записанным hash значения, все целевые копии подтверждены
        (read-back выполняется execute'ом через depends_on) и удаление идёт
        после повторного GET (CAS в _execute_delete).
        """
        lock = self.lock
        if lock is None or entry.scope != "repo":
            return
        lock_entry = lock.variables.get(name)
        if lock_entry is None or lock_entry.scope != "repo":
            # scope-переходы (repo <-> org) ведёт существующая матрица §7.6,
            # lock их не авторизует.
            return
        absent = entry.state == "absent"
        declared = {
            self.config.repos[alias].name.casefold() for alias in entry.repos
        }
        for repo_name, locked_hash in lock_entry.copies.items():
            if repo_name == LOCK_ORG_COPY:
                # Копия другого scope: lock её не удаляет.
                continue
            if repo_name.casefold() in declared:
                # Всё ещё объявленная цель: ей владеет обычный план
                # (present) или absent-план.
                continue
            alias = self._alias_for_repo_name(repo_name)
            if alias is None:
                self._add(
                    name,
                    "repo",
                    "BLOCKED",
                    "blocked",
                    repo=repo_name,
                    reason=(
                        "lock repository is not declared in harness.yml repos; "
                        "cannot verify source"
                    ),
                )
                continue
            target = self.repo_targets[alias]
            self._claim("repo", target.repo, name)
            if target.status != "ok":
                self._add(
                    name,
                    "repo",
                    "BLOCKED",
                    "blocked",
                    repo=target.repo,
                    reason=f"lock source unreadable: {target.reason}",
                )
                continue
            current = target.variables.get(name)
            if current is None:
                self._add(
                    name,
                    "repo",
                    "SKIP",
                    "noop",
                    repo=target.repo,
                    reason="lock source already absent",
                )
                continue
            current_hash = hash_value(current.get("value"))
            if current_hash != locked_hash:
                self._add(
                    name,
                    "repo",
                    "BLOCKED",
                    "blocked",
                    repo=target.repo,
                    reason=(
                        "value changed since harness.lock.yml; "
                        "source not deleted"
                    ),
                    value_hash=current_hash,
                )
                continue
            if not absent and not targets_ok:
                self._add(
                    name,
                    "repo",
                    "BLOCKED",
                    "blocked",
                    repo=target.repo,
                    reason="destination not verified; source not deleted",
                    value_hash=current_hash,
                )
                continue
            item = self._add(
                name,
                "repo",
                "DRIFT",
                "delete",
                repo=target.repo,
                reason=(
                    "state: absent from harness.lock.yml; delete after CAS"
                    if absent
                    else "repo->repo move from harness.lock.yml; "
                    "delete after read-back"
                ),
                value_hash=current_hash,
            )
            self.deletes.append(
                Op(
                    "delete",
                    target,
                    name,
                    item,
                    depends_on=tuple(upsert_ops),
                )
            )

    def _plan_absent(self, name: str, entry: hc.VariableEntry) -> None:
        if entry.scope == "org":
            target = self.org_target
            assert target is not None
            self._claim("org", None, name)
            if target.status == "skip":
                self._add(name, "org", "SKIP", "noop", reason=target.reason)
            elif target.status == "blocked":
                self._add(name, "org", "BLOCKED", "blocked", reason=target.reason)
            elif name not in target.variables:
                self._add(name, "org", "SKIP", "noop", reason="already absent")
            else:
                current = target.variables[name]
                item = self._add(
                    name, "org", "DRIFT", "delete", reason="state: absent",
                    value_hash=hash_value(current.get("value")),
                )
                self.deletes.append(
                    Op(
                        "delete",
                        target,
                        name,
                        item,
                        compare_selected=current.get("visibility") == "selected",
                    )
                )
            return

        for alias in entry.repos:
            target = self.repo_targets[alias]
            self._claim("repo", target.repo, name)
            if target.status != "ok":
                self._add(
                    name, "repo", "BLOCKED", "blocked", repo=target.repo,
                    reason=target.reason,
                )
            elif name not in target.variables:
                self._add(
                    name, "repo", "SKIP", "noop", repo=target.repo,
                    reason="already absent",
                )
            else:
                current = target.variables[name]
                item = self._add(
                    name, "repo", "DRIFT", "delete", repo=target.repo,
                    reason="state: absent",
                    value_hash=hash_value(current.get("value")),
                )
                self.deletes.append(Op("delete", target, name, item))

        # absent работает и для lock-копий вне declared repos: удаляем только
        # те, чей hash совпадает с lock (CAS в _execute_delete).
        self._plan_lock_sources(name, entry, [], targets_ok=False)

    def _scan_unmanaged(self) -> None:
        managed_casefold = {
            name.casefold(): name for name in self.config.variables
        }
        runtime_owned = set(self.config.impure.runtime_variables)
        targets: Iterable[TargetState] = list(self.repo_targets.values())
        if self.org_target is not None:
            targets = list(targets) + [self.org_target]
        for target in targets:
            if target.status != "ok":
                continue
            for name, var in target.variables.items():
                if self._is_claimed(target.scope, target.repo, name):
                    continue
                if is_runtime_name(name) or name in runtime_owned:
                    self._add(
                        name,
                        target.scope,
                        "NOISE",
                        "noop",
                        repo=target.repo,
                        reason="runtime-owned variable",
                        value_hash=hash_value(var.get("value")),
                    )
                elif name.casefold() in managed_casefold:
                    self._add(
                        name,
                        target.scope,
                        "UNMANAGED",
                        "noop",
                        repo=target.repo,
                        reason=(
                            "case variant or copy outside declared scope; "
                            "repo->repo transition needs harness.lock.yml "
                            "(§11 Q2)"
                        ),
                        value_hash=hash_value(var.get("value")),
                    )
                else:
                    self._add(
                        name,
                        target.scope,
                        "UNMANAGED",
                        "noop",
                        repo=target.repo,
                        reason="not declared in harness.yml",
                        value_hash=hash_value(var.get("value")),
                    )

    # -- исполнение ------------------------------------------------------

    def run(self, command: str) -> ReconcileResult:
        self.build()
        if command == "apply":
            self.execute()
        return ReconcileResult(command=command, items=list(self.items))

    def _upsert_order(self) -> list[Op]:
        # org-first (§7.4), затем repo; внутри scope порядок файла сохранён.
        return [
            op for op in self.upserts if op.target.scope == "org"
        ] + [op for op in self.upserts if op.target.scope == "repo"]

    def execute(self) -> None:
        success: dict[int, bool] = {}
        for op in self._upsert_order():
            success[id(op)] = self._execute_upsert(op)
        for op in self.deletes:
            if not all(success.get(id(dep), False) for dep in op.depends_on):
                op.item.klass = "BLOCKED"
                op.item.action = "blocked"
                op.item.reason = "source copy not verified; delete skipped"
                continue
            self._execute_delete(op)

    def _block(self, item: Item, reason: str) -> None:
        item.klass = "BLOCKED"
        item.action = "blocked"
        item.reason = reason

    def _same_snapshot(
        self,
        current: Mapping[str, Any],
        snapshot: Mapping[str, Any],
        *,
        compare_selected: bool = False,
    ) -> bool:
        for key in ("value", "visibility", "updated_at"):
            if snapshot.get(key) is not None and current.get(key) != snapshot.get(key):
                return False
        if compare_selected and snapshot.get("selected_ids") is not None:
            if frozenset(current.get("selected_ids") or ()) != frozenset(
                snapshot.get("selected_ids") or ()
            ):
                return False
        return True

    def _matches_desired(self, current: Mapping[str, Any], op: Op) -> bool:
        if current.get("value") != op.desired_value:
            return False
        if op.target.scope == "org":
            if current.get("visibility") != op.desired_visibility:
                return False
            if op.desired_selected_ids is not None:
                if frozenset(current.get("selected_ids") or ()) != (
                    op.desired_selected_ids
                ):
                    return False
        return True

    def _execute_upsert(self, op: Op) -> bool:
        if is_runtime_name(op.name):
            self._block(op.item, "runtime-owned name; write refused")
            return False
        target = op.target
        snapshot = target.variables.get(op.name)
        try:
            current = self._get_single(target, op.name)
        except (GitHubError, ReconcileError) as exc:
            self._block(op.item, f"read failed ({_error_text(exc)})")
            return False

        if snapshot is not None and current is not None:
            if not self._same_snapshot(
                current, snapshot, compare_selected=op.compare_selected
            ):
                self._block(op.item, "changed since plan (CAS)")
                return False
        elif snapshot is None and current is not None:
            # Кто-то создал переменную параллельно: если она уже желаемая,
            # это no-op; иначе не перезаписываем чужое изменение.
            if self._matches_desired(current, op):
                op.item.klass = "SKIP"
                op.item.action = "noop"
                op.item.reason = "already desired"
                return True
            self._block(op.item, "appeared since plan (CAS)")
            return False
        elif snapshot is not None and current is None:
            # Объект исчез: для PATCH спека разрешает создать заново по плану.
            current = None

        path = (
            _repo_path(self.owner, target.repo)
            if target.scope == "repo" and target.repo
            else _org_path(self.owner)
        )
        try:
            if current is None:
                body: dict[str, Any] = {
                    "name": op.name,
                    "value": op.desired_value,
                }
                if target.scope == "org":
                    body["visibility"] = op.desired_visibility
                    if op.desired_selected_ids is not None:
                        body["selected_repository_ids"] = sorted(
                            op.desired_selected_ids
                        )
                self.api.post(path, body)
                self.writes += 1
            else:
                if self._matches_desired(current, op):
                    op.item.klass = "SKIP"
                    op.item.action = "noop"
                    op.item.reason = "already desired"
                    return True
                body = {"value": op.desired_value}
                if target.scope == "org":
                    body["visibility"] = op.desired_visibility
                    if op.desired_selected_ids is not None:
                        body["selected_repository_ids"] = sorted(
                            op.desired_selected_ids
                        )
                self.api.patch(f"{path}/{op.name}", body)
                self.writes += 1
        except GitHubError as exc:
            self._block(op.item, f"write failed ({exc.status})")
            return False

        return self._read_back(op)

    def _read_back(self, op: Op) -> bool:
        last: BaseException | None = None
        current: dict[str, Any] | None = None
        for attempt in (1, 2):
            try:
                current = self._get_single(op.target, op.name)
                last = None
                break
            except (GitHubError, ReconcileError) as exc:
                last = exc
                status = getattr(exc, "status", None) or 0
                if attempt == 1 and status >= 500:
                    continue
                break
        if last is not None:
            self._block(op.item, f"read-back failed ({_error_text(last)})")
            return False
        if current is None:
            self._block(op.item, "read-back: variable missing")
            return False
        if not self._matches_desired(current, op):
            self._block(op.item, "read-back mismatch")
            return False
        op.item.klass = "SKIP"
        op.item.action = "noop"
        op.item.reason = "applied and verified"
        return True

    def _execute_delete(self, op: Op) -> bool:
        if is_runtime_name(op.name):
            self._block(op.item, "runtime-owned name; delete refused")
            return False
        target = op.target
        snapshot = target.variables.get(op.name)
        try:
            current = self._get_single(target, op.name)
        except (GitHubError, ReconcileError) as exc:
            self._block(op.item, f"read failed ({_error_text(exc)})")
            return False
        if current is None:
            op.item.klass = "SKIP"
            op.item.action = "noop"
            op.item.reason = "already absent"
            return True
        if snapshot is None or not self._same_snapshot(
            current, snapshot, compare_selected=op.compare_selected
        ):
            self._block(op.item, "changed since plan (CAS)")
            return False
        path = (
            _repo_path(self.owner, target.repo)
            if target.scope == "repo" and target.repo
            else _org_path(self.owner)
        )
        try:
            self.api.delete(f"{path}/{op.name}")
            self.writes += 1
        except GitHubError as exc:
            self._block(op.item, f"delete failed ({exc.status})")
            return False
        # Post-delete read-back: 404 = удалено; 200 = API всё ещё отдаёт
        # объект -> BLOCKED без повторного DELETE; ошибка чтения -> BLOCKED.
        try:
            after = self._get_single(target, op.name)
        except (GitHubError, ReconcileError) as exc:
            self._block(op.item, f"post-delete read-back failed ({_error_text(exc)})")
            return False
        if after is not None:
            self._block(op.item, "post-delete read-back: variable still present")
            return False
        op.item.klass = "SKIP"
        op.item.action = "noop"
        op.item.reason = "deleted and verified absent"
        return True


def _status_text(exc: BaseException) -> str:
    if isinstance(exc, GitHubError):
        return str(exc.status)
    if isinstance(exc, ReconcileError) and exc.status is not None:
        return str(exc.status)
    return type(exc).__name__


def _error_text(exc: BaseException) -> str:
    """Короткая причина для BLOCKED: status для GitHub, сообщение для своих."""
    if isinstance(exc, GitHubError):
        return str(exc.status)
    return str(exc) or type(exc).__name__


# ---------------------------------------------------------------------------
# Drift-отчёт (§8.2): value-free payload, hash-маркер, один комментарий
# ---------------------------------------------------------------------------


def report_payload(result: ReconcileResult) -> dict[str, Any]:
    """Value-free отчёт: имена/классы/причины/hash, никогда значения."""
    counts = result.counts
    items = [
        {
            "action": item.action,
            "class": item.klass,
            "name": item.name,
            "reason": item.reason,
            "repo": item.repo or "",
            "scope": item.scope,
            "value_hash": item.value_hash or "",
        }
        for item in result.items
    ]
    items.sort(
        key=lambda entry: (
            entry["class"],
            entry["scope"],
            entry["repo"],
            entry["name"],
            entry["action"],
            entry["reason"],
        )
    )
    return {
        "blocking": result.blocking,
        "classes": {name: counts[name] for name in CLASSES if counts.get(name)},
        "items": items,
        "mode": result.command,
    }


def canonical_report(payload: Mapping[str, Any]) -> str:
    """Детерминированная сериализация с явным разделителем \\u001f."""
    fields: list[str] = []
    for key in sorted(payload):
        fields.append(
            f"{key}="
            + json.dumps(
                payload[key],
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            )
        )
    return "\u001f".join(fields)


def report_marker(payload: Mapping[str, Any]) -> str:
    digest = hashlib.sha256(
        canonical_report(payload).encode("utf-8")
    ).hexdigest()[:16]
    return f"{MARKER_PREFIX}{digest} -->"


def render_comment(payload: Mapping[str, Any], *, marker: str) -> str:
    lines = [
        marker,
        "",
        "## harness.yml drift report",
        "",
        f"- mode: `{payload['mode']}` (blocking)",
        f"- blocking: {'yes' if payload.get('blocking') else 'no'}",
        "- classes: "
        + (", ".join(f"{k}={v}" for k, v in payload["classes"].items()) or "none"),
        "",
    ]
    items = payload.get("items") or []
    if items:
        lines.append("| class | scope | repo | name | action | reason | value hash |")
        lines.append("|---|---|---|---|---|---|---|")
        for item in items:
            reason = str(item["reason"]).replace("|", "\\|")
            lines.append(
                "| "
                + " | ".join(
                    [
                        str(item["class"]),
                        str(item["scope"]),
                        str(item["repo"] or "-"),
                        str(item["name"]),
                        str(item["action"]),
                        reason or "-",
                        str(item["value_hash"] or "-"),
                    ]
                )
                + " |"
            )
    else:
        lines.append("No drift: declared variables match GitHub.")
    return "\n".join(lines) + "\n"


def _comment_marker(body: str) -> str | None:
    first = (body or "").lstrip().splitlines()[0] if (body or "").strip() else ""
    if not first.startswith(MARKER_PREFIX):
        return None
    return first.strip()


def _comment_hash(marker: str | None) -> str | None:
    if not marker:
        return None
    inner = marker[len(MARKER_PREFIX) :].split("-->")[0].strip()
    return inner or None


def _list_comments(api: Any, base: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    page = 1
    while True:
        batch = (
            api.get(f"{base}?per_page={COMMENTS_PER_PAGE}&page={page}") or []
        )
        out.extend(batch)
        if len(batch) < COMMENTS_PER_PAGE:
            break
        page += 1
    return out


def publish_report(
    api: Any,
    destination: tuple[str, str, int],
    payload: Mapping[str, Any],
) -> bool:
    """Опубликовать/обновить ОДИН drift-комментарий. Без значений."""
    owner, repo, number = destination
    base = f"/repos/{owner}/{repo}/issues/{number}/comments"
    marker = report_marker(payload)
    body = render_comment(payload, marker=marker)
    try:
        existing = _list_comments(api, base)
    except GitHubError as exc:
        print(
            f"[reconcile] drift report not published: comments unreadable "
            f"({exc.status})",
            file=sys.stderr,
        )
        return False
    matching: list[dict[str, Any]] = []
    for comment in existing:
        marker_text = _comment_marker(comment.get("body") or "")
        if marker_text is not None:
            comment["_marker"] = marker_text
            matching.append(comment)

    try:
        if not matching:
            api.post(base, {"body": body})
            return True
        first = matching[0]
        if len(matching) == 1 and _comment_hash(first["_marker"]) == _comment_hash(
            marker
        ):
            return True
        api.patch(
            f"/repos/{owner}/{repo}/issues/comments/{first['id']}",
            {"body": body},
        )
        # Дубли больше не должны матчить префикс маркера.
        for duplicate in matching[1:]:
            comment_path = (
                f"/repos/{owner}/{repo}/issues/comments/{duplicate['id']}"
            )
            try:
                api.delete(comment_path)
            except GitHubError:
                stale = (duplicate.get("body") or "").replace(
                    MARKER_PREFIX, STALE_MARKER_PREFIX, 1
                )
                try:
                    api.patch(comment_path, {"body": stale})
                except GitHubError:
                    pass
    except GitHubError as exc:
        print(
            f"[reconcile] drift report not published ({exc.status})",
            file=sys.stderr,
        )
        return False
    return True


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _print_summary(result: ReconcileResult, *, stream: Any = None) -> None:
    stream = stream or sys.stdout
    for item in result.items:
        where = f"{item.scope}:{item.repo}" if item.repo else item.scope
        print(
            f"[reconcile] {item.klass} {where} {item.name} "
            f"({item.action}) {item.reason}".rstrip(),
            file=stream,
        )
    counts = result.counts
    summary = " ".join(
        f"{name}={counts[name]}" for name in CLASSES if counts.get(name)
    )
    print(f"[reconcile] summary: {summary or 'clean'}", file=stream)


def _report_destination(text: str) -> tuple[str, str, int]:
    match = re.fullmatch(r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#(\d+)", text)
    if not match:
        raise argparse.ArgumentTypeError("expected owner/repo#N")
    return match.group(1), match.group(2), int(match.group(3))


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Reconcile GitHub Actions variables declared in harness.yml "
            "(plan/apply/verify + drift report)."
        )
    )
    parser.add_argument(
        "--config", default=hc.FILENAME, help="path to harness.yml"
    )
    parser.add_argument(
        "--owner",
        default=None,
        help="runtime owner when harness.yml omits owner",
    )
    parser.add_argument(
        "--lock",
        default=None,
        metavar="PATH",
        help=(
            "managed index (default: harness.lock.yml next to --config); "
            "without it repo->repo copies stay UNMANAGED"
        ),
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--plan", action="store_true", help="read-only preview")
    modes.add_argument("--apply", action="store_true", help="apply writes")
    modes.add_argument(
        "--verify", action="store_true", help="read-only drift check (default)"
    )
    modes.add_argument(
        "--write-lock",
        default=None,
        metavar="PATH",
        help=(
            "merge harness.yml into the managed index and exit (no GitHub "
            "calls); path basename must be harness.lock.yml; commit it "
            "through the normal PR cycle"
        ),
    )
    parser.add_argument(
        "--prune",
        action="store_true",
        help=(
            "with --write-lock: drop lock entries no longer declared in "
            "harness.yml and copies outside declared repos"
        ),
    )
    parser.add_argument(
        "--report-to",
        type=_report_destination,
        default=None,
        metavar="OWNER/REPO#N",
        help="issue that receives the single drift comment",
    )
    parser.add_argument(
        "--json-out",
        nargs="?",
        const="-",
        default=None,
        metavar="PATH",
        help="write value-free JSON report (default stdout)",
    )
    args = parser.parse_args(argv)
    if args.prune and args.write_lock is None:
        parser.error("--prune requires --write-lock")
    if args.write_lock is not None and args.report_to is not None:
        parser.error("--write-lock cannot be combined with --report-to")
    return args


def _write_lock(
    args: argparse.Namespace,
    config: hc.HarnessConfig,
    config_path: Path,
) -> int:
    """--write-lock: merge harness.yml в существующий lock и атомарно записать."""
    out = Path(args.write_lock)
    if out.name != LOCK_FILENAME:
        print(
            f"[reconcile] CONFIG --write-lock path must be named "
            f"{LOCK_FILENAME}: {out}",
            file=sys.stderr,
        )
        return 1
    if args.lock is not None:
        base_path: Path | None = Path(args.lock)
    elif out.exists():
        base_path = out
    elif (config_path.parent / LOCK_FILENAME).exists():
        base_path = config_path.parent / LOCK_FILENAME
    else:
        base_path = None
    try:
        existing = (
            load_lock(base_path, required=args.lock is not None)
            if base_path is not None
            else None
        )
        if (
            existing is not None
            and existing.harness_schema != config.version
            and not args.prune
        ):
            # Fail closed: merge со старой схемой неоднозначен; --prune
            # разрешает явную полную перегенерацию.
            raise hc.ConfigError(
                ("harness_schema",),
                "existing lock harness_schema "
                f"{existing.harness_schema!r} != harness.yml version "
                f"{config.version!r}; use --prune to regenerate",
                filename=base_path.name,
            )
        write_lock_file(out, render_lock(config, existing, prune=args.prune))
    except (hc.ConfigError, OSError) as exc:
        print(f"[reconcile] CONFIG {exc}", file=sys.stderr)
        return 1
    print(f"[reconcile] lock written: {out}", file=sys.stderr)
    return 0


def main(
    argv: list[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    api: Any = None,
) -> int:
    args = _parse_args(argv)
    environ = env if env is not None else os.environ
    command = "apply" if args.apply else "plan" if args.plan else "verify"
    path = Path(args.config)
    try:
        config, _checks = hc.load_and_validate(path, runtime_owner=args.owner)
    except (hc.ConfigError, OSError) as exc:
        print(f"[reconcile] CONFIG {exc}", file=sys.stderr)
        return 1

    if args.write_lock is not None:
        return _write_lock(args, config, path)

    try:
        if args.lock is not None:
            lock = load_lock(Path(args.lock), required=True)
        else:
            lock = load_lock(path.parent / LOCK_FILENAME)
        if lock is not None and lock.harness_schema != config.version:
            # D3: сверка схемы ДО любых API-вызовов; mismatch = CONFIG
            # во всех режимах (включая plan, где иначе был бы exit 0).
            raise hc.ConfigError(
                ("harness_schema",),
                "lock harness_schema "
                f"{lock.harness_schema!r} != harness.yml version "
                f"{config.version!r}",
                filename=LOCK_FILENAME,
            )
    except (hc.ConfigError, OSError) as exc:
        print(f"[reconcile] CONFIG {exc}", file=sys.stderr)
        return 1

    if command == "apply":
        ref = environ.get("GITHUB_REF", "")
        event = environ.get("GITHUB_EVENT_NAME", "")
        if event not in ALLOWED_EVENTS or ref != DEFAULT_REF:
            print(
                "[reconcile] SKIP apply: only "
                f"{DEFAULT_REF} via {'/'.join(ALLOWED_EVENTS)} "
                f"(got ref={ref or '-'} event={event or '-'})",
                file=sys.stderr,
            )
            return 0

    client = api if api is not None else GitHub()
    reconciler = Reconciler(
        config, client, owner=config.resolved_owner, lock=lock
    )
    result = reconciler.run(command)
    payload = report_payload(result)

    if args.report_to is not None:
        publish_report(client, args.report_to, payload)

    if args.json_out == "-":
        _print_summary(result, stream=sys.stderr)
        print(
            json.dumps(
                {**payload, "blocking": result.blocking},
                indent=2,
                sort_keys=True,
            )
        )
    else:
        _print_summary(result)
        if args.json_out:
            Path(args.json_out).write_text(
                json.dumps(
                    {**payload, "blocking": result.blocking},
                    indent=2,
                    sort_keys=True,
                )
                + "\n",
                encoding="utf-8",
            )
    return result.exit_code()


if __name__ == "__main__":
    sys.exit(main())
