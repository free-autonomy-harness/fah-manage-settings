#!/usr/bin/env python3
"""A-39: identity репозиториев из fah.config.yml (листовой модуль).

Карта owner/repos живёт в fah.config.yml этого репо (магазинная копия);
здесь — её пин REPO_ANCHOR + хеш, зеркало loaders в остальных репо
(core/scripts/common.py авторитетен по образцу STREAM_ANCHOR). Любой
потребитель имён идёт через canonical_repo(): конфиг сверяется с пином,
дрейф = RepoConfigError (fail-closed). Модуль листовой: не импортирует
другие скрипты репо, чтобы не плодить циклов (channel_gen → manual_dev_merge
→ decision_model и т.п.).

Rename (fah-manage-settings → fah-manage) = правка owner/repos во всех
fah.config.yml + пина одним проходом, не поиск литералов по коду.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
FAH_CONFIG_FILE = ROOT / "fah.config.yml"

REPO_ANCHOR: dict[str, Any] = {
    "owner": "free-autonomy-harness",
    "repos": {
        "core": "fah-core",
        "manage": "fah-manage-settings",
        "verify": "fah-verify",
        "work": "fah-work",
        "shell": "fah-shell",
        "docs": "fah-docs",
        "connection": "fah-connection",
        "console": "fah-console",
    },
}
# sha256 канонического JSON карты (sort_keys, separators=(",", ":")) выше.
REPO_MAP_SHA256 = (
    "610077fd48a4db0ef5d8d0f72ff1cf93118baf4d87a8d18134606542e05fdcc0"
)
_REPO_ANCHOR_ROLES = frozenset(REPO_ANCHOR["repos"])
_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class RepoConfigError(ValueError):
    """fah.config.yml отсутствует/битый или карта owner/repos разошлась с пином."""


def _repo_map_digest(owner: Any, repos: Any) -> str:
    payload = json.dumps(
        {"owner": owner, "repos": repos}, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def validate_repo_anchor(anchor: Any = None) -> dict:
    """Строгая проверка пина: ключи/роли точ-в-точь, regex имён,
    уникальность, хеш == REPO_MAP_SHA256. Отклонение → RepoConfigError."""
    anchor = REPO_ANCHOR if anchor is None else anchor
    if not isinstance(anchor, dict) or set(anchor) != {"owner", "repos"}:
        raise RepoConfigError("REPO_ANCHOR: нужны ровно ключи owner/repos")
    owner, repos = anchor.get("owner"), anchor.get("repos")
    if not isinstance(owner, str) or not _REPO_NAME_RE.match(owner):
        raise RepoConfigError(f"REPO_ANCHOR: битый owner {owner!r}")
    if not isinstance(repos, dict) or set(repos) != _REPO_ANCHOR_ROLES:
        raise RepoConfigError(
            f"REPO_ANCHOR: роли {sorted(repos or {})} != {sorted(_REPO_ANCHOR_ROLES)}"
        )
    for role, name in repos.items():
        if not isinstance(name, str) or not _REPO_NAME_RE.match(name):
            raise RepoConfigError(f"REPO_ANCHOR: битое имя роли {role}={name!r}")
    if len(set(repos.values())) != len(repos):
        raise RepoConfigError("REPO_ANCHOR: дубли канонических имён")
    if _repo_map_digest(owner, repos) != REPO_MAP_SHA256:
        raise RepoConfigError("REPO_ANCHOR: хеш карты не совпал с REPO_MAP_SHA256")
    return anchor


validate_repo_anchor()
_FAH_CONFIG_CACHE: dict | None = None


def load_fah_config(path: Path | None = None) -> dict:
    """Ленивый загрузчик fah.config.yml: нет файла/битый YAML → {}.

    Для identity-путей используйте canonical_repo() (строгая сверка с пином)."""
    global _FAH_CONFIG_CACHE
    if path is None and _FAH_CONFIG_CACHE is not None:
        return _FAH_CONFIG_CACHE
    cfg_path = FAH_CONFIG_FILE if path is None else Path(path)
    data: dict = {}
    try:
        import yaml

        with cfg_path.open(encoding="utf-8") as fh:
            loaded = yaml.safe_load(fh)
        if isinstance(loaded, dict):
            data = loaded
    except Exception:
        data = {}
    if path is None:
        _FAH_CONFIG_CACHE = data
    return data


def canonical_repo(role: str, config: dict | None = None) -> str:
    """Канонический full_name по роли из fah.config.yml (fail-closed)."""
    cfg = load_fah_config() if config is None else config
    owner, repos = cfg.get("owner"), cfg.get("repos")
    if not isinstance(owner, str) or not isinstance(repos, dict) or not repos:
        raise RepoConfigError(
            "fah.config.yml: нет owner/repos — canonical_repo недоступен"
        )
    if owner != REPO_ANCHOR["owner"] or dict(repos) != REPO_ANCHOR["repos"]:
        raise RepoConfigError(
            "fah.config.yml: карта owner/repos разошлась с REPO_ANCHOR-пином"
        )
    if role not in repos:
        raise RepoConfigError(f"неизвестная роль репо {role!r}; роли: {sorted(repos)}")
    return f"{owner}/{repos[role]}"


def canonical_owner(config: dict | None = None) -> str:
    """Owner из той же сверенной карты."""
    cfg = load_fah_config() if config is None else config
    canonical_repo("core", cfg)  # полная сверка карты с пином
    return str(cfg["owner"])
