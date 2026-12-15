#!/usr/bin/env python3
"""harness.yml: strict YAML loader + validator + CLI.

Спецификация: HARNESS_YML.md v1.1 (docs/plan в workspace). Модуль работает
только с локальными данными: никакой сети и GitHub API.

Инварианты:
- значения переменных никогда не попадают в ошибки и вывод (только имена,
  YAML-пути и hash, если понадобится);
- loader строгий: ровно один документ, top-level map, все скаляры строками,
  без anchors/aliases/merge-ключей/явных тегов/duplicate keys/multiline;
- канонический файл валиден и для upstream owner, и для форка: owner не
  зашит литералом, только placeholder {owner}.
"""
from __future__ import annotations

import argparse
import codecs
import json
import math
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

import yaml

FILENAME = "harness.yml"
STR_TAG = "tag:yaml.org,2002:str"

# --- пределы (спека §2/§3) ---------------------------------------------------
MAX_FILE_BYTES = 256 * 1024
MAX_NODES = 10_000
MAX_DEPTH = 4
MAX_REPOS = 50
MAX_VARIABLES = 200
MAX_IMPURE_LIST = 200
MAX_MANUAL_ACTION_CHARS = 200
MAX_VALUE_BYTES = 48 * 1024
MAX_NAME_LEN = 128

# --- схемы (спека §2) -------------------------------------------------------
TOP_KEYS = frozenset({"version", "owner", "repos", "variables", "impure"})
REPO_KEYS = frozenset({"name", "kind"})
VARIABLE_KEYS = frozenset(
    {"value", "state", "scope", "repos", "visibility", "selected_repos"}
)
IMPURE_KEYS = frozenset({"secrets", "runtime_variables", "manual_actions"})
REPO_KINDS = ("harness", "console", "worker", "docs")
SCOPES = ("repo", "org")
VISIBILITIES = ("all", "private", "selected")
BASE_ALIASES = ("core", "work", "verify", "manage")

# --- runtime denylist (спека §5) -------------------------------------------
RUNTIME_DENYLIST = frozenset(
    {
        "HARNESS_PAUSED",
        "HARNESS_DRY_RUN",
        "HARNESS_DRY_RUN_ALL",
        "HARNESS_FAILURES",
        "HARNESS_SLOT_LEASE",
        "HARNESS_META_EDIT_PAUSE",
        "HARNESS_COMMENT_WATERMARK",
        "HARNESS_TARGET",
    }
)
RUNTIME_PREFIXES = ("HARNESS_TARGET_",)

# Канонический набор имён инфра-репо харнеса (спека §6.1). Это НЕ реестр из
# harness.yml: cross-check должен ловить target-репо, даже если его вписали в
# repos. Новые инфра-репо добавляются сюда отдельным изменением.
INFRA_REPOS = frozenset(
    {
        "fah-core",
        "fah-work",
        "fah-console",
        "fah-verify",
        "fah-connection",
        "fah-manage-settings",
        "fah-docs",
        "fah-shell",
        "oauth-worker-tool",
        # Контент-инфраструктура (хроника) тоже инфра-репо харнеса.
        "fah-chronicle",
    }
)

# --- регексы (спека §4) -----------------------------------------------------
NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
ALIAS_RE = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
REPO_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
SECRET_LIKE_RE = re.compile(
    r"(^|_)(API_KEY|TOKEN|SECRET|PASSWORD|PRIVATE_KEY)(_[0-9]+)?$"
)
PLACEHOLDER_RE = re.compile(r"\{(owner|repos\.([a-z][a-z0-9-]{0,39}))\}")
SECRET_NAME_ALLOWLIST = frozenset({"HARNESS_KEY_SLOTS"})


class ConfigError(Exception):
    """CONFIG-ошибка: `harness.yml[:line:col]: <yaml-path>: <message>`.

    Сообщение никогда не содержит значений переменных.
    """

    def __init__(
        self,
        path: tuple[Any, ...] | str,
        message: str,
        *,
        mark: yaml.Mark | None = None,
        filename: str = FILENAME,
    ) -> None:
        self.yaml_path = path if isinstance(path, str) else format_path(path)
        self.message = message
        self.mark = mark
        self.filename = filename
        where = filename
        if mark is not None:
            where = f"{filename}:{mark.line + 1}:{mark.column + 1}"
        prefix = f"{self.yaml_path}: " if self.yaml_path else ""
        super().__init__(f"{where}: {prefix}{message}")


def format_path(parts: tuple[Any, ...]) -> str:
    out = ""
    for part in parts:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out = f"{out}.{part}" if out else str(part)
    return out


# ---------------------------------------------------------------------------
# Strict loader (спека §3)
# ---------------------------------------------------------------------------


@dataclass
class Loaded:
    data: Any
    marks: dict[tuple[Any, ...], yaml.Mark] = field(default_factory=dict)


def _tag_name(tag: str | None) -> str:
    if tag and tag.startswith("tag:yaml.org,2002:"):
        return tag.rsplit(":", 1)[-1]
    return tag or "unknown"


def _check_events(text: str, filename: str) -> None:
    """Event-проход: документы, anchors/aliases/tags, глубина, узлы, стиль."""

    def fail(message: str, mark: yaml.Mark | None = None) -> None:
        raise ConfigError("", message, mark=mark, filename=filename)

    documents = 0
    nodes = 0
    depth = 0
    for event in yaml.parse(text, Loader=yaml.SafeLoader):
        if isinstance(event, yaml.DocumentStartEvent):
            documents += 1
            if documents > 1:
                fail("multiple YAML documents are forbidden", event.start_mark)
        elif isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
            nodes += 1
            depth += 1
            if depth > MAX_DEPTH:
                fail(
                    f"nesting depth exceeds {MAX_DEPTH} containers",
                    event.start_mark,
                )
            if getattr(event, "anchor", None) is not None:
                fail("anchors are forbidden", event.start_mark)
            if getattr(event, "tag", None) is not None or (
                getattr(event, "implicit", True) is False
            ):
                fail("explicit tags are forbidden", event.start_mark)
        elif isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
            depth -= 1
        elif isinstance(event, yaml.AliasEvent):
            fail("aliases are forbidden", event.start_mark)
        elif isinstance(event, yaml.ScalarEvent):
            nodes += 1
            if event.anchor is not None:
                fail("anchors are forbidden", event.start_mark)
            if event.tag is not None:
                fail("explicit tags are forbidden", event.start_mark)
            if event.style in ("|", ">"):
                fail("block scalars are forbidden", event.start_mark)
            # Plain multiline скаляры YAML складывает в одну строку через
            # пробел, поэтому ловим и по маркам (end_mark на другой строке).
            if (
                event.end_mark.line != event.start_mark.line
                or "\n" in event.value
                or "\r" in event.value
            ):
                fail("multiline scalars are forbidden", event.start_mark)
        if nodes > MAX_NODES:
            fail(f"too many YAML nodes (limit {MAX_NODES})", event.start_mark)


def _construct(
    node: yaml.Node,
    path: tuple[Any, ...],
    depth: int,
    marks: dict[tuple[Any, ...], yaml.Mark],
    filename: str,
) -> Any:
    """Собрать plain dict/list/str; отвергнуть коэрцию и duplicate keys."""

    def fail(message: str, mark: yaml.Mark | None = None) -> None:
        raise ConfigError(path, message, mark=mark, filename=filename)

    marks[path] = node.start_mark
    if isinstance(node, yaml.ScalarNode):
        if node.tag != STR_TAG:
            fail(
                f"non-string scalar ({_tag_name(node.tag)}); quote the value",
                node.start_mark,
            )
        return node.value
    if isinstance(node, yaml.SequenceNode):
        if depth > MAX_DEPTH:
            fail(f"nesting depth exceeds {MAX_DEPTH} containers", node.start_mark)
        return [
            _construct(child, path + (index,), depth + 1, marks, filename)
            for index, child in enumerate(node.value)
        ]
    if isinstance(node, yaml.MappingNode):
        if depth > MAX_DEPTH:
            fail(f"nesting depth exceeds {MAX_DEPTH} containers", node.start_mark)
        out: dict[str, Any] = {}
        seen: dict[str, str] = {}
        for key_node, value_node in node.value:
            if isinstance(key_node, yaml.ScalarNode) and key_node.value == "<<":
                fail("merge keys are forbidden", key_node.start_mark)
            if not isinstance(key_node, yaml.ScalarNode) or key_node.tag != STR_TAG:
                fail("mapping keys must be strings", key_node.start_mark)
            key = key_node.value
            if key in out:
                fail(f"duplicate key {key!r}", key_node.start_mark)
            folded = key.casefold()
            if folded in seen:
                fail(
                    f"duplicate key (casefold): {seen[folded]!r} and {key!r}",
                    key_node.start_mark,
                )
            seen[folded] = key
            out[key] = _construct(
                value_node, path + (key,), depth + 1, marks, filename
            )
        return out
    fail(f"unsupported YAML node {type(node).__name__}", node.start_mark)
    raise AssertionError("unreachable")


def load_strict(data: bytes, *, filename: str = FILENAME) -> Loaded:
    """Разобрать harness.yml строгим loader'ом (спека §3)."""

    def fail(message: str, mark: yaml.Mark | None = None) -> None:
        raise ConfigError("", message, mark=mark, filename=filename)

    if len(data) > MAX_FILE_BYTES:
        fail(f"file too large ({len(data)} bytes > {MAX_FILE_BYTES})")
    if data.startswith(codecs.BOM_UTF8):
        fail("UTF-8 BOM is forbidden")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        fail(f"invalid UTF-8 at byte {exc.start}")
    if not text.strip():
        fail("empty document")
    try:
        _check_events(text, filename)
        node = yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
        fail(f"invalid YAML: {problem}", mark)
    if node is None:
        fail("empty document")
    if not isinstance(node, yaml.MappingNode):
        fail("top-level must be a mapping", node.start_mark)
    marks: dict[tuple[Any, ...], yaml.Mark] = {}
    document = _construct(node, (), 1, marks, filename)
    return Loaded(document, marks)


# ---------------------------------------------------------------------------
# Validator (спека §2/§4/§5)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RepoEntry:
    alias: str
    name: str
    kind: str


@dataclass(frozen=True)
class VariableEntry:
    name: str
    scope: str
    repos: tuple[str, ...]
    value: str | None = None  # шаблон до подстановки
    resolved_value: str | None = None  # после подстановки; не печатать
    state: str | None = None
    visibility: str | None = None
    selected_repos: tuple[str, ...] = ()


@dataclass(frozen=True)
class ImpureEntry:
    secrets: tuple[str, ...] = ()
    runtime_variables: tuple[str, ...] = ()
    manual_actions: tuple[str, ...] = ()


@dataclass(frozen=True)
class HarnessConfig:
    version: str
    owner: str | None
    resolved_owner: str
    repos: dict[str, RepoEntry]
    variables: dict[str, VariableEntry]
    impure: ImpureEntry


# --- secret-scan (эвристика, не гарантия; спека §4.2) -----------------------
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("github-fine-grained", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("stripe-key", re.compile(r"\bsk_live_[0-9A-Za-z]{20,}\b")),
    ("npm-token", re.compile(r"\bnpm_[A-Za-z0-9]{36}\b")),
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
)
_HIGH_ENTROPY_CANDIDATE_RE = re.compile(r"[A-Za-z0-9+/=_-]{40,}")


def _shannon_entropy(text: str) -> float:
    if not text:
        return 0.0
    counts: dict[str, int] = {}
    for char in text:
        counts[char] = counts.get(char, 0) + 1
    total = len(text)
    return -sum(
        (count / total) * math.log2(count / total) for count in counts.values()
    )


def _secret_scan_rule(value: str) -> str | None:
    for rule, pattern in _SECRET_PATTERNS:
        if pattern.search(value):
            return rule
    for match in _HIGH_ENTROPY_CANDIDATE_RE.finditer(value):
        candidate = match.group(0)
        if (
            len(candidate) >= 40
            and _shannon_entropy(candidate) >= 4.5
            and any(c.islower() for c in candidate)
            and any(c.isupper() for c in candidate)
            and any(c.isdigit() for c in candidate)
        ):
            return "high-entropy"
    return None


def _check_owner_text(owner: str, path: tuple[Any, ...], *, what: str) -> None:
    if len(owner) > 39 or not OWNER_RE.match(owner):
        raise ConfigError(path, f"{what} must be a GitHub login (1..39 chars)")


def _is_runtime_name(name: str) -> bool:
    return name in RUNTIME_DENYLIST or name.startswith(RUNTIME_PREFIXES)


def _check_alias_list(
    raw: Any,
    path: tuple[Any, ...],
    repos: Mapping[str, RepoEntry],
    *,
    field_name: str,
) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise ConfigError(path, f"{field_name} must be a non-empty list of aliases")
    seen: dict[str, str] = {}
    out: list[str] = []
    for index, item in enumerate(raw):
        item_path = path + (index,)
        if not isinstance(item, str):
            raise ConfigError(item_path, "alias must be a string")
        if item not in repos:
            raise ConfigError(
                item_path,
                f"unknown alias {item!r}; declare it in repos",
            )
        folded = item.casefold()
        if folded in seen:
            raise ConfigError(item_path, f"duplicate alias {item!r}")
        seen[folded] = item
        out.append(item)
    return tuple(out)


def _check_value_template(
    template: str,
    path: tuple[Any, ...],
    *,
    owner: str,
    repos: Mapping[str, RepoEntry],
) -> str:
    """parse -> substitute -> re-validate; вернуть resolved value."""

    if "${{" in template:
        raise ConfigError(
            path, "Actions expression ${{ ... }} is forbidden in values"
        )

    # Literal owner проверяется по шаблону ДО подстановки (иначе {owner}
    # заблокирует сам себя).
    without_owner = template.replace("{owner}", "")
    if owner.casefold() in without_owner.casefold():
        raise ConfigError(
            path, "literal owner in value is forbidden; use {owner} placeholder"
        )

    resolved_parts: list[str] = []
    position = 0
    for match in PLACEHOLDER_RE.finditer(template):
        chunk = template[position : match.start()]
        if "{" in chunk or "}" in chunk:
            raise ConfigError(
                path, "stray brace in value; only {owner}/{repos.<alias>} placeholders are allowed"
            )
        resolved_parts.append(chunk)
        token = match.group(1)
        if token == "owner":
            resolved_parts.append(owner)
        else:
            alias = match.group(2)
            if alias not in repos:
                raise ConfigError(
                    path, f"placeholder {{repos.{alias}}}: unknown alias"
                )
            resolved_parts.append(repos[alias].name)
        position = match.end()
    tail = template[position:]
    if "{" in tail or "}" in tail:
        raise ConfigError(
            path, "stray brace in value; only {owner}/{repos.<alias>} placeholders are allowed"
        )
    resolved_parts.append(tail)
    resolved = "".join(resolved_parts)

    if not resolved.isprintable():
        raise ConfigError(
            path, "value must be one printable line (no control characters)"
        )
    if len(resolved.encode("utf-8")) > MAX_VALUE_BYTES:
        raise ConfigError(
            path, f"value exceeds {MAX_VALUE_BYTES} bytes (48 KiB)"
        )
    rule = _secret_scan_rule(resolved)
    if rule is not None:
        raise ConfigError(
            path, f"secret-scan: value looks like a secret (rule {rule})"
        )
    return resolved


def _check_impure_name(
    name: str,
    path: tuple[Any, ...],
    registry: dict[str, str],
    *,
    section: str,
) -> None:
    if len(name) > MAX_NAME_LEN or not NAME_RE.match(name):
        raise ConfigError(
            path, "name must match ^[A-Z][A-Z0-9_]*$ (max 128 chars)"
        )
    if _is_runtime_name(name):
        raise ConfigError(path, "runtime-owned name is forbidden in harness.yml")
    if name == "HARNESS_KEY_SLOTS":
        raise ConfigError(
            path, "HARNESS_KEY_SLOTS belongs to variables, not impure"
        )
    if name.startswith("GITHUB_"):
        raise ConfigError(path, "GITHUB_ prefix is reserved by GitHub")
    folded = name.casefold()
    if folded in registry:
        raise ConfigError(
            path, f"duplicate name (casefold) with {registry[folded]}"
        )
    registry[folded] = f"impure.{section}.{name}"


def validate_config(
    document: Any,
    *,
    runtime_owner: str | None = None,
    marks: Mapping[tuple[Any, ...], yaml.Mark] | None = None,
    filename: str = FILENAME,
) -> HarnessConfig:
    """Провалидировать разобранный документ и вернуть HarnessConfig."""

    marks = marks or {}

    def fail(
        path: tuple[Any, ...], message: str, mark: yaml.Mark | None = None
    ) -> None:
        raise ConfigError(
            path,
            message,
            mark=mark if mark is not None else marks.get(path),
            filename=filename,
        )

    def expect_mapping(
        value: Any, path: tuple[Any, ...], allowed: frozenset[str]
    ) -> dict[str, Any]:
        if not isinstance(value, dict):
            fail(path, "must be a mapping")
        for key in value:
            if key not in allowed:
                fail(
                    path + (key,),
                    f"unknown key (allowed: {', '.join(sorted(allowed))})",
                )
        return value

    if not isinstance(document, dict):
        fail((), "top-level must be a mapping")
    for key in document:
        if key not in TOP_KEYS:
            fail(
                (key,),
                f"unknown key (allowed: {', '.join(sorted(TOP_KEYS))})",
            )

    # version -----------------------------------------------------------------
    if "version" not in document:
        fail(("version",), "missing required key")
    version = document["version"]
    if version != "1":
        fail(("version",), 'version must be "1"')

    # owner -------------------------------------------------------------------
    owner_value = document.get("owner")
    if owner_value is not None:
        if not isinstance(owner_value, str):
            fail(("owner",), "must be a string")
        _check_owner_text(owner_value, ("owner",), what="owner")
        resolved_owner = owner_value
    else:
        if not isinstance(runtime_owner, str) or not runtime_owner:
            fail(
                ("owner",),
                "owner is not declared in harness.yml and no runtime owner was provided",
            )
        _check_owner_text(runtime_owner, ("owner",), what="runtime owner")
        resolved_owner = runtime_owner

    # repos -------------------------------------------------------------------
    if "repos" not in document:
        fail(("repos",), "missing required key")
    repos_raw = document["repos"]
    if not isinstance(repos_raw, dict):
        fail(("repos",), "must be a mapping")
    if not 1 <= len(repos_raw) <= MAX_REPOS:
        fail(("repos",), f"must declare 1..{MAX_REPOS} repositories")
    repos: dict[str, RepoEntry] = {}
    alias_folded: dict[str, str] = {}
    name_folded: dict[str, str] = {}
    for alias, entry_raw in repos_raw.items():
        path = ("repos", alias)
        if not isinstance(alias, str) or not ALIAS_RE.match(alias):
            fail(path, "alias must match ^[a-z][a-z0-9-]{0,39}$")
        if alias.casefold() in alias_folded:
            fail(path, f"duplicate alias (casefold) with {alias_folded[alias.casefold()]!r}")
        alias_folded[alias.casefold()] = alias
        entry = expect_mapping(entry_raw, path, REPO_KEYS)
        if "name" not in entry:
            fail(path + ("name",), "missing required key")
        if "kind" not in entry:
            fail(path + ("kind",), "missing required key")
        name = entry["name"]
        if not isinstance(name, str) or not REPO_NAME_RE.match(name) or name in (".", ".."):
            fail(
                path + ("name",),
                "name must be a bare repo name ^[A-Za-z0-9._-]{1,100}$ (not . or ..)",
            )
        if name.casefold() in name_folded:
            fail(
                path + ("name",),
                f"duplicate repo name (casefold) with {name_folded[name.casefold()]!r}",
            )
        name_folded[name.casefold()] = name
        kind = entry["kind"]
        if kind not in REPO_KINDS:
            fail(
                path + ("kind",),
                f"must be one of {'|'.join(REPO_KINDS)}",
            )
        repos[alias] = RepoEntry(alias=alias, name=name, kind=kind)
    for base in BASE_ALIASES:
        if base not in repos:
            fail(("repos",), f"missing required base alias {base!r}")

    # variables ---------------------------------------------------------------
    registry: dict[str, str] = {}
    variables_raw = document.get("variables", {})
    if not isinstance(variables_raw, dict):
        fail(("variables",), "must be a mapping")
    if len(variables_raw) > MAX_VARIABLES:
        fail(("variables",), f"must declare at most {MAX_VARIABLES} variables")
    variables: dict[str, VariableEntry] = {}
    for name, entry_raw in variables_raw.items():
        path = ("variables", name)
        if (
            not isinstance(name, str)
            or len(name) > MAX_NAME_LEN
            or not NAME_RE.match(name)
        ):
            fail(path, "name must match ^[A-Z][A-Z0-9_]*$ (max 128 chars)")
        if name.startswith("GITHUB_"):
            fail(path, "GITHUB_ prefix is reserved by GitHub")
        if name not in SECRET_NAME_ALLOWLIST and (
            SECRET_LIKE_RE.search(name) or "_API_KEY_" in name
        ):
            fail(
                path,
                "secret-like name is not allowed in variables (use impure.secrets)",
            )
        if _is_runtime_name(name):
            fail(path, "runtime-owned name is forbidden in harness.yml")
        folded = name.casefold()
        if folded in registry:
            fail(path, f"duplicate name (casefold) with {registry[folded]}")
        registry[folded] = f"variables.{name}"

        entry = expect_mapping(entry_raw, path, VARIABLE_KEYS)
        has_value = "value" in entry
        has_state = "state" in entry
        if has_value == has_state:
            fail(path, "exactly one of value/state is required")

        scope = entry.get("scope", "repo")
        if scope not in SCOPES:
            fail(path + ("scope",), "scope must be repo or org")

        if "repos" not in entry:
            fail(path + ("repos",), "missing required key")
        entry_repos = _check_alias_list(
            entry["repos"], path + ("repos",), repos, field_name="repos"
        )

        value: str | None = None
        resolved_value: str | None = None
        state: str | None = None
        visibility: str | None = None
        selected_repos: tuple[str, ...] = ()

        if has_state:
            state = entry["state"]
            if state != "absent":
                fail(path + ("state",), 'state must be "absent"')
            for forbidden in ("visibility", "selected_repos"):
                if forbidden in entry:
                    fail(
                        path + (forbidden,),
                        f"{forbidden} is forbidden with state: absent",
                    )
        else:
            value = entry["value"]
            if not isinstance(value, str):
                fail(path + ("value",), "must be a string")
            resolved_value = _check_value_template(
                value, path + ("value",), owner=resolved_owner, repos=repos
            )
            if scope == "repo":
                for forbidden in ("visibility", "selected_repos"):
                    if forbidden in entry:
                        fail(
                            path + (forbidden,),
                            f"{forbidden} is only allowed for org scope",
                        )
            else:
                if "visibility" not in entry:
                    fail(
                        path + ("visibility",),
                        "visibility is required for org scope",
                    )
                visibility = entry["visibility"]
                if visibility not in VISIBILITIES:
                    fail(
                        path + ("visibility",),
                        f"visibility must be one of {'|'.join(VISIBILITIES)}",
                    )
                if visibility == "selected":
                    if "selected_repos" not in entry:
                        fail(
                            path + ("selected_repos",),
                            "selected_repos is required for visibility: selected",
                        )
                    selected_repos = _check_alias_list(
                        entry["selected_repos"],
                        path + ("selected_repos",),
                        repos,
                        field_name="selected_repos",
                    )
                    missing = [
                        alias for alias in entry_repos if alias not in selected_repos
                    ]
                    if missing:
                        fail(
                            path + ("selected_repos",),
                            f"repos must be a subset of selected_repos (missing: {', '.join(missing)})",
                        )
                elif "selected_repos" in entry:
                    fail(
                        path + ("selected_repos",),
                        "selected_repos is only allowed with visibility: selected",
                    )

        variables[name] = VariableEntry(
            name=name,
            scope=scope,
            repos=entry_repos,
            value=value,
            resolved_value=resolved_value,
            state=state,
            visibility=visibility,
            selected_repos=selected_repos,
        )

    # impure ------------------------------------------------------------------
    impure_raw = document.get("impure", {})
    impure_map = expect_mapping(impure_raw, ("impure",), IMPURE_KEYS)

    def impure_list(key: str) -> list[Any]:
        raw = impure_map.get(key, [])
        if not isinstance(raw, list):
            fail(("impure", key), "must be a list")
        if len(raw) > MAX_IMPURE_LIST:
            fail(("impure", key), f"must contain at most {MAX_IMPURE_LIST} items")
        return raw

    secrets: list[str] = []
    for index, item in enumerate(impure_list("secrets")):
        path = ("impure", "secrets", index)
        if not isinstance(item, str):
            fail(path, "must be a string")
        _check_impure_name(item, path, registry, section="secrets")
        secrets.append(item)

    runtime_variables: list[str] = []
    for index, item in enumerate(impure_list("runtime_variables")):
        path = ("impure", "runtime_variables", index)
        if not isinstance(item, str):
            fail(path, "must be a string")
        _check_impure_name(item, path, registry, section="runtime_variables")
        runtime_variables.append(item)

    manual_actions: list[str] = []
    seen_actions: set[str] = set()
    for index, item in enumerate(impure_list("manual_actions")):
        path = ("impure", "manual_actions", index)
        if not isinstance(item, str):
            fail(path, "must be a string")
        if len(item) > MAX_MANUAL_ACTION_CHARS:
            fail(path, f"must be at most {MAX_MANUAL_ACTION_CHARS} characters")
        if not item.isprintable() or "\n" in item or "\r" in item:
            fail(path, "must be one printable line")
        stripped = item.strip()
        if stripped in seen_actions:
            fail(path, "duplicate manual action")
        seen_actions.add(stripped)
        rule = _secret_scan_rule(item)
        if rule is not None:
            fail(path, f"secret-scan: text looks like a secret (rule {rule})")
        manual_actions.append(item)

    return HarnessConfig(
        version=version,
        owner=owner_value,
        resolved_owner=resolved_owner,
        repos=repos,
        variables=variables,
        impure=ImpureEntry(
            secrets=tuple(secrets),
            runtime_variables=tuple(runtime_variables),
            manual_actions=tuple(manual_actions),
        ),
    )


# ---------------------------------------------------------------------------
# Cross-checks (спека §6.1) — только локальные данные
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Check:
    status: str  # OK | SKIP | INFO
    message: str


def _repo_names(config: HarnessConfig) -> dict[str, str]:
    return {entry.name.casefold(): entry.name for entry in config.repos.values()}


def check_settings(config: HarnessConfig, settings: Mapping[str, Any]) -> Check:
    """owner/task_repo/targets/repositories из settings.yml."""
    owner = config.resolved_owner
    settings_owner = settings.get("owner")
    if settings_owner is not None and str(settings_owner).casefold() != owner.casefold():
        raise ConfigError(
            ("owner",),
            f"owner {owner!r} does not match settings.yml owner {settings_owner!r}",
        )
    names = _repo_names(config)
    task_repo = settings.get("task_repo")
    if task_repo:
        full = str(task_repo)
        if "/" not in full:
            raise ConfigError(("repos",), f"settings.yml task_repo {full!r} is not owner/name")
        task_owner, task_name = full.split("/", 1)
        if task_owner.casefold() != owner.casefold():
            raise ConfigError(
                ("owner",),
                f"settings.yml task_repo owner {task_owner!r} != {owner!r}",
            )
        if task_name.casefold() not in names:
            raise ConfigError(
                ("repos",),
                f"settings.yml task_repo {task_name!r} is not in the repos registry",
            )
    for entry in settings.get("repositories") or []:
        if not isinstance(entry, dict):
            continue
        full = str(entry.get("repo", ""))
        if "/" not in full:
            continue
        repo_owner, repo_name = full.split("/", 1)
        if repo_name.casefold() in names and repo_owner.casefold() != owner.casefold():
            raise ConfigError(
                ("owner",),
                f"settings.yml repository {full!r} owner != {owner!r}",
            )
    targets = settings.get("targets") or {}
    if not isinstance(targets, dict):
        raise ConfigError(("repos",), "settings.yml targets must be a mapping")
    for alias, full in targets.items():
        full = str(full)
        if "/" not in full:
            continue
        target_owner, target_name = full.split("/", 1)
        if target_name.casefold() not in names:
            continue
        if target_owner.casefold() != owner.casefold():
            raise ConfigError(
                ("owner",),
                f"settings.yml target {alias!r} owner != {owner!r}",
            )
        if target_name not in INFRA_REPOS:
            raise ConfigError(
                ("repos",),
                f"settings.yml target {alias!r} ({target_name}) is not an infra repo "
                "and cannot be in harness.yml repos",
            )
    return Check("OK", "settings.yml: owner/task_repo/targets/repositories consistent")


def check_app_manifest(config: HarnessConfig, manifest: Mapping[str, Any]) -> Check:
    installation = manifest.get("installation") or {}
    if not isinstance(installation, dict):
        raise ConfigError((), "app manifest installation must be a mapping")
    manifest_owner = installation.get("owner") or manifest.get("owner")
    if manifest_owner and str(manifest_owner).casefold() != config.resolved_owner.casefold():
        raise ConfigError(
            ("owner",),
            "owner does not match the App manifest installation owner",
        )
    return Check("OK", "app manifest: owner consistent")


def read_core_targets(core_dir: Path) -> dict[str, str]:
    """alias -> owner/name из <core>/targets/*.yml."""
    targets: dict[str, str] = {}
    targets_dir = core_dir / "targets"
    if not targets_dir.is_dir():
        raise FileNotFoundError(f"{targets_dir} is not a directory")
    for path in sorted(targets_dir.glob("*.yml")) + sorted(targets_dir.glob("*.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(data, dict):
            continue
        repo = data.get("repo")
        if not isinstance(repo, str) or "/" not in repo:
            continue
        alias = data.get("alias") or path.stem
        targets[str(alias)] = repo
    return targets


def check_core_targets(
    config: HarnessConfig, targets: Mapping[str, str] | None, *, source: str
) -> Check:
    if targets is None:
        return Check(
            "SKIP",
            f"core targets unavailable ({source}); cross-check skipped "
            "(pass --core-dir with a local fah-core checkout)",
        )
    names = _repo_names(config)
    problems = []
    for alias, full in sorted(targets.items()):
        repo_name = full.split("/", 1)[-1]
        if repo_name in INFRA_REPOS:
            continue
        if repo_name.casefold() in names:
            problems.append(f"{alias}={full}")
    if problems:
        raise ConfigError(
            ("repos",),
            "non-infra target repos cannot be declared in harness.yml repos: "
            + ", ".join(problems),
        )
    return Check("OK", f"core targets: {len(targets)} manifests checked ({source})")


def resolve_core_dir(
    core_dir: str | Path | None,
    core_repo: str | None,
    harness_path: Path,
) -> Path | None:
    """Найти локальный checkout core. Сеть в PR1 не используется."""
    if core_dir:
        return Path(core_dir)
    if not core_repo:
        return None
    name = core_repo.split("/")[-1]
    roots = [Path.cwd(), harness_path.parent, harness_path.parent.parent]
    for root in roots:
        for candidate in (root / name, root / "core"):
            if (candidate / "targets").is_dir():
                return candidate
    return None


# ---------------------------------------------------------------------------
# Высокоуровневый API + CLI
# ---------------------------------------------------------------------------


def _load_plain_mapping(source: str | Path, *, what: str) -> dict[str, Any]:
    """Прочитать settings.yml/app-manifest.yml: YAMLError -> ConfigError."""
    source_path = Path(source)
    try:
        data = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
        raise ConfigError(
            (),
            f"invalid YAML: {problem}",
            mark=mark,
            filename=str(source_path),
        ) from None
    if not isinstance(data, dict):
        raise ConfigError((), f"{source_path}: {what} must be a mapping")
    return data


def load_and_validate(
    path: Path,
    *,
    runtime_owner: str | None = None,
    settings_path: str | Path | None = None,
    app_manifest_path: str | Path | None = None,
    core_dir: str | Path | None = None,
    core_repo: str | None = None,
    strict: bool = False,
) -> tuple[HarnessConfig, list[Check]]:
    loaded = load_strict(path.read_bytes(), filename=path.name)
    config = validate_config(
        loaded.data,
        runtime_owner=runtime_owner,
        marks=loaded.marks,
        filename=path.name,
    )
    checks: list[Check] = []
    if settings_path is not None:
        settings = _load_plain_mapping(settings_path, what="settings.yml")
        checks.append(check_settings(config, settings))
    else:
        checks.append(Check("SKIP", "settings.yml not provided (--settings)"))
    if app_manifest_path is not None:
        manifest = _load_plain_mapping(app_manifest_path, what="app manifest")
        checks.append(check_app_manifest(config, manifest))
    else:
        checks.append(Check("SKIP", "app manifest not provided (--app-manifest)"))
    resolved_core = resolve_core_dir(core_dir, core_repo, path)
    targets: dict[str, str] | None = None
    source = "no core checkout"
    if resolved_core is not None:
        source = str(resolved_core)
        try:
            targets = read_core_targets(resolved_core)
        except (OSError, yaml.YAMLError):
            targets = None
    checks.append(check_core_targets(config, targets, source=source))
    if strict:
        skipped = [check for check in checks if check.status == "SKIP"]
        if skipped:
            raise ConfigError(
                (),
                "strict mode: " + "; ".join(check.message for check in skipped),
            )
    return config, checks


def _report(config: HarnessConfig, checks: list[Check], path: Path) -> dict[str, Any]:
    """Value-free отчёт (для --json и человекочитаемого вывода)."""
    return {
        "ok": True,
        "file": str(path),
        "owner": config.resolved_owner,
        "owner_declared": config.owner is not None,
        "repos": {
            alias: {"name": entry.name, "kind": entry.kind}
            for alias, entry in config.repos.items()
        },
        "variables": [
            {
                "name": entry.name,
                "scope": entry.scope,
                "state": entry.state or "value",
                "repos": list(entry.repos),
                "visibility": entry.visibility,
                "selected_repos": list(entry.selected_repos),
            }
            for entry in config.variables.values()
        ],
        "impure": {
            "secrets": list(config.impure.secrets),
            "runtime_variables": list(config.impure.runtime_variables),
            "manual_actions": len(config.impure.manual_actions),
        },
        "checks": [{"status": check.status, "message": check.message} for check in checks],
        "errors": [],
    }


def _print_human(report: Mapping[str, Any]) -> None:
    print(
        f"OK {report['file']}: owner={report['owner']} "
        f"repos={len(report['repos'])} variables={len(report['variables'])}"
    )
    for alias, entry in report["repos"].items():
        print(f"  repo {alias} = {entry['name']} ({entry['kind']})")
    for entry in report["variables"]:
        scope = entry["scope"]
        target = entry["state"]
        if entry["visibility"]:
            target += f"/{entry['visibility']}"
        print(f"  variable {entry['name']} ({scope}: {', '.join(entry['repos'])}; {target})")
    impure = report["impure"]
    print(
        "  impure: "
        f"secrets={len(impure['secrets'])} "
        f"runtime_variables={len(impure['runtime_variables'])} "
        f"manual_actions={impure['manual_actions']}"
    )
    for check in report["checks"]:
        print(f"  cross-check [{check['status']}] {check['message']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Strict loader + validator for harness.yml (no network)."
    )
    parser.add_argument(
        "harness", nargs="?", default=FILENAME, help="path to harness.yml"
    )
    parser.add_argument(
        "--owner",
        default=None,
        help="runtime owner (GitHub login) used when harness.yml omits owner",
    )
    parser.add_argument("--settings", default=None, help="path to settings.yml")
    parser.add_argument(
        "--app-manifest", default=None, help="path to bootstrap/app-manifest.yml"
    )
    parser.add_argument(
        "--core-dir", default=None, help="local fah-core checkout with targets/"
    )
    parser.add_argument(
        "--core-repo",
        default=None,
        metavar="OWNER/REPO",
        help="core repo name; a matching local checkout is searched for (no network)",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="fail when a cross-check is SKIPped for missing input",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable report")
    args = parser.parse_args(argv)

    path = Path(args.harness)
    try:
        config, checks = load_and_validate(
            path,
            runtime_owner=args.owner,
            settings_path=args.settings,
            app_manifest_path=args.app_manifest,
            core_dir=args.core_dir,
            core_repo=args.core_repo,
            strict=args.strict,
        )
    except (ConfigError, OSError) as exc:
        if args.json:
            payload = {
                "ok": False,
                "file": str(path),
                "errors": [str(exc)],
                "checks": [],
            }
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(str(exc), file=sys.stderr)
        return 1
    report = _report(config, checks, path)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        _print_human(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
