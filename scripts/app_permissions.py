#!/usr/bin/env python3
"""Проверка прав Admin App free-autonomy-harness-settings (самообслуживание).

Зачем: права App меняются только руками в UI GitHub, но спрашивать владельца
«а выдано ли право X?» каждый раз нельзя. Этот скрипт снимает ФАКТ через API
и сравнивает его с файлом-источником `bootstrap/app-manifest.yml`:

- `GET /installation` — права, реально выданные установке App в org;
- `GET /installation/repositories` — покрытие репозиториев;
- практические пробы на репо: metadata / issues / Actions variables.

Отчёт: JSON (--out) + markdown (--summary/stdout). Exit code 1, если не хватает
обязательных прав (fail-closed), 0 — если всё на месте. `--report` — не падать
(для дневника: показать разрыв и продолжить работу).

Особенность GitHub, на которой уже обожглись: переменные репо
(`/repos/{owner}/{repo}/actions/variables`) требуют репозиторное право
**Variables**, а не Actions. «Actions variables» — это org-level право
(другой ресурс). Поэтому в манифесте variables и actions — разные строки.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gh import GitHub  # noqa: E402  (после sys.path — чтобы работало и из tests)

DEFAULT_MANIFEST = "bootstrap/app-manifest.yml"
DEFAULT_REPO = "free-autonomy-harness/harness-sandbox"

# Уровни доступа: read < write < admin.
LEVELS = {"none": 0, "read": 1, "write": 2, "admin": 3}

# Что означает конкретный отказ API — какое право чинить.
PROBE_HINTS = {
    "repo": "установка App не покрывает репо (или нет administration/metadata)",
    "issues": "issues: read/write",
    "variables": "variables: read/write (Repository permissions -> Variables)",
}


class PermissionsError(RuntimeError):
    """Ошибка проверки прав (сеть, API, битый манифест)."""


def level(value: Any) -> int:
    """Числовой уровень права: none/read/write/admin."""
    return LEVELS.get(str(value or "").strip().lower(), 0)


def load_manifest(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Прочитать манифест прав (источник истины)."""
    file = Path(path)
    if not file.is_file():
        raise PermissionsError(f"нет файла прав: {file}")
    try:
        import yaml  # PyYAML (requirements.txt)
    except ImportError as exc:  # pragma: no cover
        raise PermissionsError(
            "нужен PyYAML: pip install -r requirements.txt"
        ) from exc
    data = yaml.safe_load(file.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise PermissionsError(f"манифест {file} — не словарь")
    return data


def required_permissions(manifest: dict[str, Any]) -> dict[str, str]:
    """Обязательные права из манифеста (required_permissions)."""
    required = manifest.get("required_permissions") or {}
    if not isinstance(required, dict) or not required:
        raise PermissionsError(
            "в манифесте нет required_permissions — нечего проверять"
        )
    return {str(k): str(v) for k, v in required.items()}


def compare(required: dict[str, str], granted: dict[str, Any]) -> dict[str, Any]:
    """Сравнить требуемые права с выданными. missing = прав не хватает."""
    missing: dict[str, str] = {}
    insufficient: dict[str, str] = {}
    for name, need in required.items():
        have = level(granted.get(name))
        if have == 0:
            missing[name] = need
        elif have < level(need):
            insufficient[name] = f"{need} (есть {granted.get(name)})"
    return {
        "ok": not missing and not insufficient,
        "missing": missing,
        "insufficient": insufficient,
        "granted": {k: str(v) for k, v in sorted(granted.items())},
    }


def installation_permissions(gh: Any) -> dict[str, Any]:
    """Права, реально выданные установке App: GET /installation."""
    try:
        data = gh.get("/installation") or {}
    except Exception as exc:  # noqa: BLE001
        raise PermissionsError(f"не удалось прочитать /installation: {exc}") from exc
    permissions = data.get("permissions") or {}
    return {
        "id": data.get("id"),
        "account": (data.get("account") or {}).get("login"),
        "repository_selection": data.get("repository_selection"),
        "permissions": {str(k): str(v) for k, v in permissions.items()},
    }


def installation_repository_count(gh: Any) -> int | None:
    """Сколько репозиториев покрывает установка."""
    try:
        data = gh.get("/installation/repositories?per_page=1") or {}
    except Exception:  # noqa: BLE001 — это диагностика, не критично
        return None
    total = data.get("total_count")
    return int(total) if isinstance(total, int) else None


def _probe_get(gh: Any, path: str) -> int | None:
    """GET с кодом ответа; None — исключение (не HTTP-ошибка)."""
    try:
        gh.get(path)
        return 200
    except Exception as exc:  # noqa: BLE001
        status = getattr(exc, "status", None)
        return int(status) if isinstance(status, int) else None


def probe_repo(gh: Any, repo: str) -> dict[str, Any]:
    """Практические пробы на репо: что реально работает токеном."""
    probes: dict[str, Any] = {}
    probes["repo"] = _probe_get(gh, f"/repos/{repo}")
    probes["issues"] = _probe_get(gh, f"/repos/{repo}/issues?per_page=1")
    probes["variables"] = _probe_get(gh, f"/repos/{repo}/actions/variables")
    denied = [name for name, status in probes.items() if status in (401, 403)]
    return {
        "repo": repo,
        "statuses": probes,
        "denied": denied,
        "hints": {name: PROBE_HINTS.get(name, name) for name in denied},
    }


def build_report(
    gh: Any,
    manifest: dict[str, Any],
    repo: str = DEFAULT_REPO,
) -> dict[str, Any]:
    """Собрать полный отчёт: манифест vs факт vs пробы."""
    required = required_permissions(manifest)
    installation = installation_permissions(gh)
    granted = installation["permissions"]
    comparison = compare(required, granted)
    probe = probe_repo(gh, repo)
    # Проба variables важнее декларации: именно она ловит «Variables не выдано».
    if probe["statuses"].get("variables") in (401, 403):
        comparison["ok"] = False
        comparison.setdefault("missing", {})["variables"] = "write"
    return {
        "app": manifest.get("name", "unknown"),
        "installation": {
            "id": installation["id"],
            "account": installation["account"],
            "repository_selection": installation["repository_selection"],
            "repositories_covered": installation_repository_count(gh),
        },
        "required": required,
        "declared": manifest.get("default_permissions") or {},
        "granted": comparison["granted"],
        "missing": comparison["missing"],
        "insufficient": comparison["insufficient"],
        "probe": probe,
        "ok": comparison["ok"],
    }


def report_hash(report: dict[str, Any]) -> str:
    """Стабильный хэш отчёта (для дедупликации комментариев в дневнике)."""
    stable = json.dumps(
        {
            "ok": report.get("ok"),
            "missing": report.get("missing"),
            "insufficient": report.get("insufficient"),
            "granted": report.get("granted"),
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(stable.encode("utf-8")).hexdigest()[:12]


def format_report(report: dict[str, Any]) -> str:
    """Markdown-отчёт для дневника и step summary."""
    lines = [
        f"### Права App `{report.get('app')}` — "
        + ("в порядке ✅" if report.get("ok") else "есть пробелы ❌"),
        "",
        f"- установка: id `{report['installation'].get('id')}`, "
        f"org `{report['installation'].get('account')}`, "
        f"репозиториев покрыто: {report['installation'].get('repositories_covered')}",
        f"- хэш: `{report_hash(report)}`",
        "",
        "| право | нужно | выдано |",
        "|---|---|---|",
    ]
    required = report.get("required") or {}
    granted = report.get("granted") or {}
    for name, need in required.items():
        have = granted.get(name, "—")
        mark = "" if level(have) >= level(need) else " ❌"
        lines.append(f"| `{name}` | {need} | {have}{mark} |")
    missing = report.get("missing") or {}
    insufficient = report.get("insufficient") or {}
    probe = report.get("probe") or {}
    if missing or insufficient:
        lines += ["", "**Чего не хватает:**"]
        for name, need in missing.items():
            lines.append(f"- `{name}`: нужно {need} — в UI App: Repository permissions → {name}")
        for name, detail in insufficient.items():
            lines.append(f"- `{name}`: {detail}")
        denied = (probe.get("hints") or {})
        for name, hint in denied.items():
            lines.append(f"- проба `{name}` отказана: {hint}")
        lines += ["", "Права App меняются только руками в UI GitHub."]
    return "\n".join(lines)


def post_report_to_issue(
    gh: Any,
    repo: str,
    number: int,
    report: dict[str, Any],
    marker: str = "app-permissions",
) -> str:
    """Опубликовать отчёт в issue (дневник). Один комментарий на изменение.

    Дедупликация: если последний комментарий с маркером имеет тот же хэш —
    новый комментарий не создаётся (дневник не засоряется).
    """
    digest = report_hash(report)
    body = f"<!-- {marker}:sha={digest} -->\n{format_report(report)}"
    try:
        comments = gh.get(f"/repos/{repo}/issues/{number}/comments?per_page=30") or []
    except Exception:  # noqa: BLE001 — без истории просто пишем
        comments = []
    latest: str | None = None
    for comment in comments:
        text = str((comment or {}).get("body") or "")
        if f"<!-- {marker}:sha=" in text:
            latest = text
    if latest is not None and f"<!-- {marker}:sha={digest} -->" in latest:
        return "unchanged"
    gh.post(
        f"/repos/{repo}/issues/{number}/comments",
        {"body": body},
    )
    return "posted"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="app_permissions",
        description="Проверка фактических прав Admin App по манифесту",
    )
    parser.add_argument("--manifest", default=DEFAULT_MANIFEST)
    parser.add_argument("--repo", default=DEFAULT_REPO, help="репо для практических проб")
    parser.add_argument("--out", default="", help="куда писать JSON-отчёт")
    parser.add_argument("--post-to", default="", help="owner/repo#number — issue для отчёта")
    parser.add_argument(
        "--report",
        action="store_true",
        help="не падать при нехватке прав (для дневника)",
    )
    parser.add_argument("--quiet", action="store_true", help="не печатать markdown в stdout")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    token = os.environ.get("GH_TOKEN", "").strip()
    if not token:
        print(
            "app_permissions: env GH_TOKEN не задан (в workflow — App-токен)",
            file=sys.stderr,
        )
        return 1
    try:
        manifest = load_manifest(args.manifest)
        gh = GitHub(token=token)
        report = build_report(gh, manifest, repo=args.repo)
    except PermissionsError as exc:
        print(f"app_permissions: ошибка: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"app_permissions: ошибка: {exc}", file=sys.stderr)
        return 1

    if args.out:
        Path(args.out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    if not args.quiet:
        print(format_report(report))
    if args.post_to:
        target, _, number = args.post_to.partition("#")
        if not number.isdigit():
            print(f"app_permissions: неверный --post-to {args.post_to!r}", file=sys.stderr)
            return 1
        try:
            action = post_report_to_issue(gh, target, int(number), report)
        except Exception as exc:  # noqa: BLE001
            print(f"app_permissions: не удалось опубликовать отчёт: {exc}", file=sys.stderr)
            return 1
        print(f"app_permissions: дневник: {action}")
    if not report.get("ok") and not args.report:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
