#!/usr/bin/env python3
"""Синхронизация канонической identity-карты из магазинного репо (A-39).

Источник правды shared-блока (``owner``/``repos``/``repo_aliases``) —
``fah.config.yml`` этого репо (fah-manage-settings): его пишет в том
числе будущая консоль. Каждый остальной репо хранит СВОЮ копию блока и
пин-хеш карты в лоадере; runtime-подтягивания нет (fail-closed при
дрейфе — см. fah_config.canonical_repo). Этот скрипт разносит правку:

* ``apply-all``: в каждый checkout-цель переписывает shared-блок в
  fah.config.yml (остальные секции файла не трогает), REPO_ANCHOR и
  REPO_MAP_SHA256-пин в лоадере, якорные литералы в пин-тесте;
* ``check-all``: только проверка (exit 1 при любом дрейфе), без записей.

Workflow ``manage / config-sync`` зовёт apply-all по пушу конфига в main
и открывает PR в каждый изменившийся репо обычным гейтом (native CI +
meta-review + trusted merger по exact SHA). Скрипт сам ничего не мержит
и не диспатчит. Секреты не нужны и не печатаются.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from fah_config import REPO_ANCHOR  # noqa: E402

ROLES: tuple[str, ...] = tuple(REPO_ANCHOR["repos"])
# Роль -> (лоадер с пином, пин-тест) относительно корня репо; None — только конфиг.
TARGETS: dict[str, tuple[str | None, str | None]] = {
    "core": ("scripts/common.py", "tests/test_repo_config.py"),
    "work": ("scripts/repo_scope.py", "tests/test_repo_config.py"),
    "verify": ("scripts/review_streams.py", "tests/test_repo_config.py"),
    "manage": ("scripts/fah_config.py", "tests/test_repo_config.py"),
    "shell": ("scripts/key_select.py", "tests/test_repo_config.py"),
    "console": (None, None),
    "proxy": (None, None),
    "connection": (None, None),
    "docs": (None, None),
}
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]*$")
_SHARED_TOP = ("owner", "repos", "repo_aliases")
# Вложенные shared-секции (не скаляры): шаблоны ключей и моделей.
_SHARED_SECTIONS = ("api_keys", "model_templates")
# Top-level секции, которые НЕ синхронизируются: у каждого репо свои
# (лимиты/очереди/модели). Всё остальное скалярное — shared extras
# (будущие консольные настройки: выбор модели/провайдера и т.п.).
_PER_REPO_TOP = (
    "providers",
    "models",
    "merge",
    "unconfirmed",
    "spec_merge",
    "version",
    "review",
    "immune_review",
    "review_fix",
    # Per-repo секции целей (не разносятся и не вырезаются): allowlist
    # операторов (core/work/verify), triage/issue_watcher (core), harness2/
    # test_user (work). Список расширяется по мере появления секций в
    # конфигах целей; load_shared на цели обязан их пропускать.
    "operators",
    "triage",
    "issue_watcher",
    "harness2",
    "test_user",
)


class ConfigSyncError(ValueError):
    """Битый source/target конфиг или расхождение, которое нельзя починить молча."""


def load_shared(path: Path) -> dict[str, Any]:
    """Прочитать и строго провалидировать shared-блок конфига."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigSyncError(f"{path}: не читается YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigSyncError(f"{path}: top-level не mapping")
    owner, repos = data.get("owner"), data.get("repos")
    if not isinstance(owner, str) or not _NAME_RE.match(owner):
        raise ConfigSyncError(f"{path}: битый owner {owner!r}")
    if not isinstance(repos, dict) or set(repos) != set(ROLES):
        raise ConfigSyncError(f"{path}: repos роли {sorted(repos or {})} != {sorted(ROLES)}")
    for role, name in repos.items():
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise ConfigSyncError(f"{path}: битое имя {role}={name!r}")
    if len(set(repos.values())) != len(repos):
        raise ConfigSyncError(f"{path}: дубли имён в repos")
    shared: dict[str, Any] = {"owner": owner, "repos": dict(repos)}
    aliases = data.get("repo_aliases")
    if aliases:
        if not isinstance(aliases, dict):
            raise ConfigSyncError(f"{path}: repo_aliases не mapping")
        clean: dict[str, str] = {}
        for key, target in aliases.items():
            if not _TOKEN_RE.match(str(key)) or not _TOKEN_RE.match(str(target)):
                raise ConfigSyncError(f"{path}: битый алиас {key!r} -> {target!r}")
            clean[str(key)] = str(target)
        shared["repo_aliases"] = clean
    api_keys = data.get("api_keys")
    if api_keys:
        if not isinstance(api_keys, dict):
            raise ConfigSyncError(f"{path}: api_keys не mapping")
        clean_keys: dict[str, Any] = {}
        for family, rng in api_keys.items():
            if not re.match(r"^[A-Z][A-Z0-9_]*$", str(family)):
                raise ConfigSyncError(f"{path}: битое семейство ключей {family!r}")
            if not isinstance(rng, dict):
                raise ConfigSyncError(f"{path}: api_keys.{family} не mapping")
            lo, hi = rng.get("from"), rng.get("to")
            if (
                not isinstance(lo, int) or isinstance(lo, bool)
                or not isinstance(hi, int) or isinstance(hi, bool)
                or not (1 <= lo <= hi <= 64)
            ):
                raise ConfigSyncError(f"{path}: api_keys.{family} диапазон вне 1..64: {rng!r}")
            entry: dict[str, Any] = {"from": lo, "to": hi}
            selection = rng.get("selection")
            if selection is not None:
                if selection != "random":
                    raise ConfigSyncError(
                        f"{path}: api_keys.{family} selection только random: {selection!r}"
                    )
                entry["selection"] = selection
            clean_keys[str(family)] = entry
        shared["api_keys"] = clean_keys
    templates = data.get("model_templates")
    if templates:
        if not isinstance(templates, dict):
            raise ConfigSyncError(f"{path}: model_templates не mapping")
        clean_templates: dict[str, Any] = {}
        for alias, entry in templates.items():
            if not isinstance(entry, dict):
                raise ConfigSyncError(f"{path}: model_templates.{alias} не mapping")
            provider = entry.get("provider")
            model = entry.get("model")
            family = entry.get("api_key_family")
            if not all(isinstance(v, str) and v for v in (provider, model, family)):
                raise ConfigSyncError(
                    f"{path}: model_templates.{alias} нужны provider/model/api_key_family"
                )
            clean_templates[str(alias)] = {
                "provider": provider,
                "model": model,
                "api_key_family": family,
            }
        shared["model_templates"] = clean_templates
    extras: dict[str, Any] = {}
    for key, value in data.items():
        if key in _SHARED_TOP or key in _PER_REPO_TOP or key in _SHARED_SECTIONS:
            continue
        if not isinstance(value, (str, int, bool)):
            raise ConfigSyncError(f"{path}: top-level {key!r} не скаляр и не shared — синк не умеет")
        extras[str(key)] = value
    shared["extras"] = extras
    return shared


def map_digest(shared: dict[str, Any]) -> str:
    """Тот же digest, что пинят лоадеры (канонический JSON owner/repos)."""
    payload = json.dumps(
        {"owner": shared["owner"], "repos": shared["repos"]},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def render_shared_block(shared: dict[str, Any]) -> str:
    lines = [
        "# Shared-блок синхронизируется из fah-manage-settings",
        "# (scripts/config_sync.py, workflow manage / config-sync): вручную не править.",
        f"owner: {shared['owner']}",
        "repos:",
    ]
    lines += [f"  {role}: {name}" for role, name in shared["repos"].items()]
    if shared.get("repo_aliases"):
        lines.append("repo_aliases:")
        lines += [f"  {key}: {target}" for key, target in shared["repo_aliases"].items()]
    if shared.get("api_keys"):
        lines.append("api_keys:")
        for family, rng in shared["api_keys"].items():
            lines.append(f"  {family}:")
            lines.append(f"    from: {rng['from']}")
            lines.append(f"    to: {rng['to']}")
            if rng.get("selection"):
                lines.append(f"    selection: {rng['selection']}")
    if shared.get("model_templates"):
        lines.append("model_templates:")
        for alias, entry in shared["model_templates"].items():
            lines.append(f"  {alias}:")
            lines += [
                f"    provider: {entry['provider']}",
                f"    model: {entry['model']}",
                f"    api_key_family: {entry['api_key_family']}",
            ]
    for key, value in (shared.get("extras") or {}).items():
        rendered = value.lower() if isinstance(value, bool) else value
        lines.append(f"{key}: {rendered}")
    return "\n".join(lines) + "\n"


_SYNC_HEADER = (
    "# Shared-блок синхронизируется из fah-manage-settings",
    "# (scripts/config_sync.py, workflow manage / config-sync): вручную не править.",
)


def replace_shared_block(text: str, shared: dict[str, Any]) -> str:
    """Заменить top-level owner/repos/repo_aliases секции, остальное сохранить."""
    # Секции extras в цели: скалярные top-level вне per-repo/shared —
    # от предыдущего синка; вырезаем все (источник перерендерит актуальные).
    stale_extras = set()
    for line in text.splitlines():
        scalar = re.match(r"^([A-Za-z_][A-Za-z0-9_-]*):\s*\S", line)
        if scalar and scalar.group(1) not in _SHARED_TOP and scalar.group(1) not in _PER_REPO_TOP:
            stale_extras.add(scalar.group(1))
    drop_top = (
        set(_SHARED_TOP) | set(_SHARED_SECTIONS) | stale_extras
        | set((shared.get("extras") or {}))
    )
    kept: list[str] = []
    skipping = False
    for line in text.splitlines():
        if line in _SYNC_HEADER:
            continue
        top = re.match(r"^([A-Za-z_][A-Za-z0-9_-]*):", line)
        if top:
            skipping = top.group(1) in drop_top
            if skipping:
                continue
        if skipping:
            if line.strip() == "" or line[:1] in (" ", "\t"):
                continue
            skipping = False
        kept.append(line)
    rest = "\n".join(kept).lstrip("\n")
    out = render_shared_block(shared) + "\n" + rest
    return out if out.endswith("\n") else out + "\n"


def _replace_pin(text: str, new_digest: str, label: str) -> str:
    anchor_at = text.find("REPO_MAP_SHA256")
    if anchor_at < 0:
        raise ConfigSyncError(f"{label}: нет REPO_MAP_SHA256")
    match = re.search(r"[0-9a-f]{64}", text[anchor_at:anchor_at + 400])
    if not match:
        raise ConfigSyncError(f"{label}: не найден хеш пина после REPO_MAP_SHA256")
    start = anchor_at + match.start()
    return text[:start] + new_digest + text[start + 64:]


def _anchor_span(text: str) -> tuple[int, int]:
    """Границы словаря якоря (REPO_ANCHOR в лоадере или expected-dict в тесте).

    Замена строго внутри span: снаружи живут одноимённые ключи с другими
    значениями (напр. TARGET_ALIAS_DRIFT ``"connection": "integrations"``
    в core/common.py раньше якоря) — их трогать нельзя."""
    match = re.search(r"REPO_ANCHOR(?:\s*:\s*dict\[[^\]]*\])?\s*=\s*\{", text)
    if match:
        open_at = text.index("{", match.start())
    else:
        owner_at = re.search(r'"owner": "[^"]*"', text)
        if not owner_at:
            raise ConfigSyncError("anchor: не найден блок REPO_ANCHOR")
        open_at = text.rfind("{", 0, owner_at.start())
        if open_at < 0:
            raise ConfigSyncError("anchor: не найден блок REPO_ANCHOR")
    depth = 0
    for idx in range(open_at, len(text)):
        if text[idx] == "{":
            depth += 1
        elif text[idx] == "}":
            depth -= 1
            if depth == 0:
                return open_at, idx + 1
    raise ConfigSyncError("anchor: незакрытый блок REPO_ANCHOR")


def _replace_anchor(text: str, shared: dict[str, Any]) -> str:
    start, end = _anchor_span(text)
    block = text[start:end]
    block, count = re.subn(r'"owner": "[^"]*"', f'"owner": "{shared["owner"]}"', block, count=1)
    if not count:
        raise ConfigSyncError("anchor: нет owner в REPO_ANCHOR")
    for role, name in shared["repos"].items():
        block, count = re.subn(rf'"{role}": "[^"]*"', f'"{role}": "{name}"', block, count=1)
        if not count:
            block = _insert_anchor_role(block, role, name)
    return text[:start] + block + text[end:]


def _insert_anchor_role(block: str, role: str, name: str) -> str:
    """Вставить новую роль в вложенный dict ``repos`` якоря (напр. proxy).

    Якорь — ``{"owner": ..., "repos": {role: name, ...}}``. Новая роль
    добавляется ПОСЛЕДНЕЙ записью внутри repos (не на верхний уровень!):
    границы repos ищутся по балансу скобок, отступ берётся у соседней
    записи, закрывающая скобка сохраняет свой отступ.
    """
    m = re.search(r'"repos"\s*:\s*\{', block)
    if not m:
        raise ConfigSyncError(f"anchor: нет repos-словаря для роли {role}")
    open_at = block.index("{", m.start())
    depth = 0
    close_at = -1
    for idx in range(open_at, len(block)):
        if block[idx] == "{":
            depth += 1
        elif block[idx] == "}":
            depth -= 1
            if depth == 0:
                close_at = idx
                break
    if close_at < 0:
        raise ConfigSyncError(f"anchor: незакрытый repos-словарь для роли {role}")
    body = block[open_at + 1 : close_at]
    existing = re.search(r'^(\s+)"[^"]+": "[^"]*"', body, re.M)
    indent = existing.group(1) if existing else "        "
    line_start = block.rfind("\n", 0, close_at) + 1
    close_indent = block[line_start:close_at] or "    "
    stripped = body.rstrip()
    if stripped and not stripped.endswith(","):
        stripped += ","
    new_body = stripped + "\n" + indent + f'"{role}": "{name}",\n' + close_indent
    return block[: open_at + 1] + new_body + block[close_at:]


def _replace_full_literals(text: str, old: dict[str, Any] | None, new: dict[str, Any]) -> str:
    if not old:
        return text
    for role, old_name in old["repos"].items():
        old_full = f'{old["owner"]}/{old_name}'
        new_full = f'{new["owner"]}/{new["repos"][role]}'
        if old_full != new_full:
            text = text.replace(old_full, new_full)
    return text


def _write_if_changed(path: Path, text: str) -> bool:
    if path.read_text(encoding="utf-8") == text:
        return False
    path.write_text(text, encoding="utf-8")
    return True


def apply_target(target_dir: Path, shared: dict[str, Any], role: str) -> list[str]:
    """Применить shared к одному checkout; вернуть изменённые относительные пути.

    Репо, чей A-39 ещё не смержен в main (лоадер без REPO_ANCHOR),
    пропускается целиком с предупреждением: синк по нему доедет после
    мержа его A-39 PR (live-кейс: первый config-sync run упал на work)."""
    if role not in TARGETS:
        raise ConfigSyncError(f"неизвестная роль цели {role!r}")
    loader_rel, test_rel = TARGETS[role]
    if loader_rel is not None:
        loader_path = target_dir / loader_rel
        if loader_path.is_file():
            try:
                _anchor_span(loader_path.read_text(encoding="utf-8"))
            except ConfigSyncError:
                print(
                    f"config_sync: SKIP {role}: нет REPO_ANCHOR в {loader_rel} "
                    "(репо ещё не мигрировало на A-39 в main)",
                    file=sys.stderr,
                )
                return []
    config_path = target_dir / "fah.config.yml"
    if not config_path.is_file():
        raise ConfigSyncError(f"{config_path}: нет fah.config.yml")
    try:
        old_shared: dict[str, Any] | None = load_shared(config_path)
    except ConfigSyncError:
        old_shared = None
    changed: list[str] = []
    if _write_if_changed(
        config_path, replace_shared_block(config_path.read_text(encoding="utf-8"), shared)
    ):
        changed.append("fah.config.yml")
    for rel, is_loader in ((loader_rel, True), (test_rel, False)):
        if rel is None:
            continue
        path = target_dir / rel
        if not path.is_file():
            raise ConfigSyncError(f"{path}: нет файла цели")
        text = path.read_text(encoding="utf-8")
        new_text = _replace_anchor(text, shared)
        if is_loader:
            new_text = _replace_pin(new_text, map_digest(shared), rel)
        new_text = _replace_full_literals(new_text, old_shared, shared)
        if _write_if_changed(path, new_text):
            changed.append(rel)
    return changed


def _anchor_values(text: str) -> dict[str, str]:
    start, end = _anchor_span(text)
    block = text[start:end]
    values: dict[str, str] = {}
    owner = re.search(r'"owner": "([^"]*)"', block)
    if owner:
        values["owner"] = owner.group(1)
    for role in ROLES:
        match = re.search(rf'"{role}": "([^"]*)"', block)
        if match:
            values[role] = match.group(1)
    return values


def check_target(target_dir: Path, shared: dict[str, Any], role: str) -> list[str]:
    """Проблемы дрейфа цели против source (пустой список = чисто)."""
    problems: list[str] = []
    config_path = target_dir / "fah.config.yml"
    try:
        current = load_shared(config_path)
    except ConfigSyncError as exc:
        return [str(exc)]
    if current.get("owner") != shared["owner"]:
        problems.append(f"owner: {current.get('owner')!r} != {shared['owner']!r}")
    if current.get("repos") != shared["repos"]:
        problems.append("repos расходятся с источником")
    if (current.get("repo_aliases") or {}) != (shared.get("repo_aliases") or {}):
        problems.append("repo_aliases расходятся с источником")
    if (current.get("extras") or {}) != (shared.get("extras") or {}):
        problems.append("extras расходятся с источником")
    if (current.get("api_keys") or {}) != (shared.get("api_keys") or {}):
        problems.append("api_keys расходятся с источником")
    if (current.get("model_templates") or {}) != (shared.get("model_templates") or {}):
        problems.append("model_templates расходятся с источником")
    loader_rel, _test_rel = TARGETS[role]
    if loader_rel is not None:
        loader_path = target_dir / loader_rel
        if not loader_path.is_file():
            problems.append(f"{loader_rel}: нет файла")
        else:
            text = loader_path.read_text(encoding="utf-8")
            pin_at = text.find("REPO_MAP_SHA256")
            pin = re.search(r"[0-9a-f]{64}", text[pin_at:pin_at + 400]) if pin_at >= 0 else None
            if not pin or pin.group(0) != map_digest(shared):
                problems.append(f"{loader_rel}: REPO_MAP_SHA256 не совпадает с источником")
            try:
                anchor = _anchor_values(text)
            except ConfigSyncError:
                problems.append(f"{loader_rel}: нет REPO_ANCHOR (репо ещё не на A-39)")
                return problems
            if anchor.get("owner") != shared["owner"] or any(
                anchor.get(role) != name for role, name in shared["repos"].items()
            ):
                problems.append(f"{loader_rel}: REPO_ANCHOR разошёлся с источником")
    return problems


def _add_role_args(parser: argparse.ArgumentParser) -> None:
    for role in ROLES:
        parser.add_argument(f"--{role}", dest=role, default=None,
                            help=f"checkout роли {role} (пропуск = не трогать)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", default=str(ROOT / "fah.config.yml"))
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("apply-all", "check-all"):
        child = sub.add_parser(name)
        _add_role_args(child)
    args = parser.parse_args(argv)
    shared = load_shared(Path(args.source))
    targets = {role: Path(getattr(args, role)) for role in ROLES if getattr(args, role)}
    if not targets:
        print("config_sync: ни одна цель не задана", file=sys.stderr)
        return 2
    if args.command == "check-all":
        problems: list[str] = []
        for role, target_dir in targets.items():
            problems += [f"{role}: {p}" for p in check_target(target_dir, shared, role)]
        for problem in problems:
            print(f"config_sync: DRIFT {problem}", file=sys.stderr)
        if problems:
            return 1
        print("config_sync: check OK (дрейфа нет)")
        return 0
    for role, target_dir in targets.items():
        changed = apply_target(target_dir, shared, role)
        label = ", ".join(changed) if changed else "без изменений"
        print(f"config_sync: {role}: {label}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
