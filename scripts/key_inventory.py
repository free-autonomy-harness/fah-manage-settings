#!/usr/bin/env python3
"""A-37: динамический inventory имён ключей и числа слотов.

Inventory строится из ФАКТИЧЕСКИ настроенных имён окружения: для каждого
провайдера из ``fah.config.yml`` проверяются базовое имя ``secret`` и
допустимые суффиксы ``secret_<N>`` из ``numbered``. Значение ключа читается
только на непустоту и сразу отбрасывается — оно никогда не возвращается, не
сохраняется и не печатается. Наружу отдаются только имена.

Число слотов = сумма ``limit`` по всем живым ключам (лимит задаётся
декларативно на провайдера в ``fah.config.yml``, не константой в коде).
Приоритет источника лимита: env-override ``HARNESS_KEY_LIMIT_<PROVIDER>``
(например ``HARNESS_KEY_LIMIT_SUBQ``) > ``providers.<p>.limit``. Пустое,
нечисловое, нулевое или отрицательное значение переменной не роняет
inventory: оно игнорируется с warning, и действует лимит из конфига.
Значение переменной никогда не печатается — только её имя и число-лимит.
Если ни одного ключа нет, сохраняется прежний коридор: ``HARNESS_KEY_SLOTS``
из окружения (ASCII-число >= 1), иначе 1 — ровно прежнее поведение.

Отчётный инструмент: он ничего не публикует в GitHub variables и не правит
``harness.yml``. Потребитель слотов — dispatch в fah-core, и он читает
``vars.HARNESS_KEY_SLOTS``, пока не смержена fah-core#329. После её merge
переменную можно удалить из ``harness.yml`` и подключить этот inventory к
dispatch; до тех пор ``HARNESS_KEY_SLOTS`` остаётся управляемым механизмом.

CLI::

    python3 scripts/key_inventory.py
    python3 scripts/key_inventory.py --json
    python3 scripts/key_inventory.py --config fah.config.yml
"""
from __future__ import annotations

import argparse
import errno
import json
import os
import re
import sys
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import yaml

import harness_config as hc

FILENAME = "fah.config.yml"
LEGACY_SLOTS_ENV = "HARNESS_KEY_SLOTS"
LIMIT_ENV_PREFIX = "HARNESS_KEY_LIMIT_"
DEFAULT_CORRIDOR = 1
# Разрешённые top-level ключи конфига: providers читает этот inventory,
# models.<alias> -- decision-клиент (Nemotron), merge -- retry-policy merge-train,
# spec_merge -- allowlist/max_files доверенного merge SPEC PR (scripts/spec_merge.py),
# version -- схема файла, owner/repos -- identity-карта A-39 (scripts/fah_config.py).
# Неизвестный ключ по-прежнему fail-closed.
_ALLOWED_TOP_LEVEL = frozenset(
    {
        "merge",
        "spec_merge",
        "review_fix",
        "unconfirmed",
        "immune_review",
        "version",
        "providers",
        "models",
        "owner",
        "repos",
        "repo_aliases",
        "api_keys",
        "model_templates",
    }
)

_DIGITS_RE = re.compile(r"^[0-9]+$")
_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_PROVIDER_RE = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
_MAX_NAME_LEN = 128


class KeyInventoryError(Exception):
    """CONFIG-ошибка: путь и правило, никогда не значение."""


@dataclass(frozen=True)
class Provider:
    """Один провайдер из fah.config.yml (только имена и лимиты)."""

    name: str
    secret: str
    first: int
    last: int
    limit: int

    def candidates(self) -> tuple[str, ...]:
        """Базовое имя + допустимые нумерованные варианты, по порядку."""
        names = [self.secret]
        names.extend(f"{self.secret}_{index}" for index in range(self.first, self.last + 1))
        return tuple(names)


@dataclass(frozen=True)
class ProviderInventory:
    name: str
    secret: str
    limit: int
    keys: tuple[str, ...]

    @property
    def slots(self) -> int:
        return len(self.keys) * self.limit


@dataclass(frozen=True)
class KeyInventory:
    providers: tuple[ProviderInventory, ...]
    slots: int
    source: str  # "inventory" | "legacy"

    @property
    def keys(self) -> tuple[str, ...]:
        return tuple(name for provider in self.providers for name in provider.keys)


def _is_int(raw: Any) -> bool:
    return isinstance(raw, int) and not isinstance(raw, bool)


# fah.config.yml — оператор-локальный доверенный конфиг; лимит выровнен
# с harness_config.MAX_FILE_BYTES (256 КиБ).
MAX_CONFIG_FILE_BYTES = hc.MAX_FILE_BYTES


def _read_config_text(path: Path) -> str:
    """Прочитать fah.config.yml с лимитом байт (symlink-follow допустим)."""
    with path.open("rb") as fh:
        raw = fh.read(MAX_CONFIG_FILE_BYTES + 1)
    if len(raw) > MAX_CONFIG_FILE_BYTES:
        raise OSError(
            errno.EFBIG,
            f"config too large (> {MAX_CONFIG_FILE_BYTES} bytes; fail-closed): {path}",
        )
    return raw.decode("utf-8")


def load_providers(path: str | Path = FILENAME) -> tuple[Provider, ...]:
    """Прочитать и провалидировать fah.config.yml (без значений)."""
    config_path = Path(path)
    try:
        data = yaml.safe_load(_read_config_text(config_path))
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f":{mark.line + 1}:{mark.column + 1}" if mark is not None else ""
        problem = getattr(exc, "problem", None) or "invalid YAML"
        raise KeyInventoryError(f"{config_path}{where}: invalid YAML: {problem}") from None
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise KeyInventoryError(f"{config_path}: top-level must be a mapping")
    # models.<alias> -- decision-модели (например Nemotron); inventory их не
    # читает, но и не должен считать весь конфиг невалидным из-за них.
    unknown = sorted(set(data) - _ALLOWED_TOP_LEVEL)
    if unknown:
        raise KeyInventoryError(
            f"{config_path}: unknown top-level key {unknown[0]!r} "
            f"(allowed: {', '.join(sorted(_ALLOWED_TOP_LEVEL))})"
        )
    if "version" in data and data["version"] not in (1, "1"):
        raise KeyInventoryError(f"{config_path}: version must be 1")
    raw_providers = data.get("providers", {})
    if not isinstance(raw_providers, dict):
        raise KeyInventoryError(f"{config_path}: providers must be a mapping")

    providers: list[Provider] = []
    seen_names: dict[str, str] = {}
    seen_secrets: dict[str, str] = {}
    for name, entry in raw_providers.items():
        path = ("providers", name)
        where = f"{config_path}: {'.'.join(str(part) for part in path)}"
        if not isinstance(name, str) or not _PROVIDER_RE.match(name):
            raise KeyInventoryError(
                f"{where}: provider name must match ^[a-z][a-z0-9-]{{0,39}}$"
            )
        folded = name.casefold()
        if folded in seen_names:
            raise KeyInventoryError(
                f"{where}: duplicate provider name (casefold) with {seen_names[folded]!r}"
            )
        seen_names[folded] = name
        if not isinstance(entry, dict):
            raise KeyInventoryError(f"{where}: must be a mapping")
        unknown_entry = sorted(set(entry) - {"secret", "numbered", "limit"})
        if unknown_entry:
            raise KeyInventoryError(
                f"{where}.{unknown_entry[0]}: unknown key "
                "(allowed: limit, numbered, secret)"
            )
        secret = entry.get("secret")
        if (
            not isinstance(secret, str)
            or len(secret) > _MAX_NAME_LEN
            or not _NAME_RE.match(secret)
        ):
            raise KeyInventoryError(
                f"{where}.secret: must match ^[A-Z][A-Z0-9_]*$ (max {_MAX_NAME_LEN} chars)"
            )
        if secret.casefold() in seen_secrets:
            raise KeyInventoryError(
                f"{where}.secret: duplicate base name with "
                f"{seen_secrets[secret.casefold()]!r}"
            )
        seen_secrets[secret.casefold()] = name
        numbered = entry.get("numbered")
        if not isinstance(numbered, dict):
            raise KeyInventoryError(f"{where}.numbered: must be a mapping")
        unknown_numbered = sorted(set(numbered) - {"from", "to"})
        if unknown_numbered:
            raise KeyInventoryError(
                f"{where}.numbered.{unknown_numbered[0]}: unknown key (allowed: from, to)"
            )
        first = numbered.get("from")
        last = numbered.get("to")
        for field_name, value in (("from", first), ("to", last)):
            if not _is_int(value) or not 1 <= value <= _MAX_NAME_LEN:
                raise KeyInventoryError(
                    f"{where}.numbered.{field_name}: must be an integer 1..{_MAX_NAME_LEN}"
                )
        if first > last:
            raise KeyInventoryError(f"{where}.numbered: from must be <= to")
        limit = entry.get("limit")
        if not _is_int(limit) or limit < 1:
            raise KeyInventoryError(f"{where}.limit: must be an integer >= 1")
        providers.append(
            Provider(name=name, secret=secret, first=first, last=last, limit=limit)
        )

    seen_candidates: dict[str, str] = {}
    for provider in providers:
        for candidate in provider.candidates():
            folded = candidate.casefold()
            if folded in seen_candidates:
                raise KeyInventoryError(
                    f"{config_path}: key name {candidate!r} of provider "
                    f"{provider.name!r} collides with {seen_candidates[folded]!r}"
                )
            seen_candidates[folded] = provider.name
    return tuple(providers)


def has_value(env: Mapping[str, str], name: str) -> bool:
    """Настроен ли ключ: только проверка непустоты, значение не возвращается."""
    value = env.get(name)
    if value is None:
        return False
    return bool(str(value).strip())


def legacy_corridor(env: Mapping[str, str]) -> int:
    """Прежний коридор при пустом наборе ключей: HARNESS_KEY_SLOTS или 1."""
    raw = str(env.get(LEGACY_SLOTS_ENV) or "").strip()
    if _DIGITS_RE.match(raw) and int(raw) >= 1:
        return int(raw)
    return DEFAULT_CORRIDOR


def limit_env_name(provider: str) -> str:
    """Имя env-override лимита: HARNESS_KEY_LIMIT_<PROVIDER> (``-`` -> ``_``)."""
    return f"{LIMIT_ENV_PREFIX}{provider.upper().replace('-', '_')}"


def effective_limit(provider: Provider, env: Mapping[str, str]) -> int:
    """Лимит на один ключ: env-override приоритетнее конфига.

    Допустимо только ASCII-число >= 1. Пустое/нечисловое/0/отрицательное
    значение не роняет inventory: возвращается ``provider.limit``, а в
    warning попадают лишь имя переменной и число-лимит (никогда значение).
    Переменные для провайдеров, которых нет в конфиге, не читаются.
    """
    name = limit_env_name(provider.name)
    raw_value = env.get(name)
    if raw_value is None:
        return provider.limit
    raw = str(raw_value).strip()
    if _DIGITS_RE.match(raw) and int(raw) >= 1:
        return int(raw)
    warnings.warn(
        f"{name}: invalid key limit ignored (expected an ASCII integer >= 1); "
        f"using config limit {provider.limit}",
        stacklevel=2,
    )
    return provider.limit


def discover(
    providers: Sequence[Provider],
    env: Mapping[str, str] | None = None,
) -> KeyInventory:
    """Inventory фактических имён ключей и сумма их декларативных лимитов."""
    source_env: Mapping[str, str] = os.environ if env is None else env
    provider_inventory = tuple(
        ProviderInventory(
            name=provider.name,
            secret=provider.secret,
            limit=effective_limit(provider, source_env),
            keys=tuple(
                candidate
                for candidate in provider.candidates()
                if has_value(source_env, candidate)
            ),
        )
        for provider in providers
    )
    if any(provider.keys for provider in provider_inventory):
        return KeyInventory(
            providers=provider_inventory,
            slots=sum(provider.slots for provider in provider_inventory),
            source="inventory",
        )
    return KeyInventory(
        providers=provider_inventory,
        slots=legacy_corridor(source_env),
        source="legacy",
    )


def report(inventory: KeyInventory, *, config: str = FILENAME) -> dict[str, Any]:
    """Value-free отчёт: только имена, лимиты и числа."""
    return {
        "config": str(config),
        "source": inventory.source,
        "slots": inventory.slots,
        "keys": list(inventory.keys),
        "providers": [
            {
                "name": provider.name,
                "secret": provider.secret,
                "limit": provider.limit,
                "keys": list(provider.keys),
                "slots": provider.slots,
            }
            for provider in inventory.providers
        ],
    }


def format_human(inventory: KeyInventory) -> str:
    parts = []
    for provider in inventory.providers:
        names = ", ".join(provider.keys) if provider.keys else "-"
        parts.append(
            f"{provider.name} [{names}] limit={provider.limit}/key "
            f"slots={provider.slots}"
        )
    return "\n".join(
        [
            "key inventory: " + "; ".join(parts),
            f"slots: {inventory.slots} ({inventory.source})",
        ]
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Dynamic key inventory and slot count (names only, no values)."
    )
    parser.add_argument(
        "--config",
        default=str(Path(__file__).resolve().parents[1] / FILENAME),
        help=f"path to {FILENAME}",
    )
    parser.add_argument("--json", action="store_true", help="value-free JSON report")
    args = parser.parse_args(argv)
    try:
        providers = load_providers(args.config)
        inventory = discover(providers)
    except (KeyInventoryError, OSError) as exc:
        print(f"key_inventory: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report(inventory, config=Path(args.config).name), sort_keys=True))
    else:
        print(format_human(inventory))
    return 0


if __name__ == "__main__":
    sys.exit(main())
