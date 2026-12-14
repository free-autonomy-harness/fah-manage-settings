#!/usr/bin/env python3
"""Проверка прав Admin App free-autonomy-harness-settings (самообслуживание).

Зачем: права App меняются только руками в UI GitHub, но спрашивать владельца
«а выдано ли право X?» каждый раз нельзя. Этот скрипт снимает ФАКТ через API
и сравнивает его с файлом-источником `bootstrap/app-manifest.yml`:

- `GET /app/installations` через JWT App — права, реально выданные установке;
- `GET /installation/repositories` — покрытие репозиториев installation-токеном;
- практические пробы на репо: metadata / issues / Actions variables.

JWT-источник и пробы независимы: если подписать JWT или прочитать список
установок не удалось, отчёт всё равно строится по пробам, а неизвестный уровень
прав не принимается за отсутствие права. Но и за «ok» он не принимается:
granted_source=unavailable → ok=False (unknown) и exit 1 без `--report`
(fail-closed, пока права не подтверждены).

Отчёт: JSON (--out) + markdown в stdout (--quiet отключает). Exit code 1,
если не хватает обязательных прав (fail-closed), 0 — если всё на месте.
`--report` — не падать (для дневника: показать разрыв и продолжить работу).

Особенность GitHub, на которой уже обожглись: переменные репо
(`/repos/{owner}/{repo}/actions/variables`) требуют репозиторное право
**Variables**, а не Actions. «Actions variables» — это org-level право
(другой ресурс). Поэтому в манифесте variables и actions — разные строки.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gh import GitHub  # noqa: E402  (после sys.path — чтобы работало и из tests)

DEFAULT_MANIFEST = "bootstrap/app-manifest.yml"
DEFAULT_REPO = "free-autonomy-harness/fain"

# owner/org и repo из GitHub: буквы/цифры/._- без пробелов и без пустых
# сегментов; такой же permissive-формат проверяет CLI до любых API-запросов.
OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?$")
REPO_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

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


def _normalize_private_key(private_key_pem: str | bytes) -> str:
    """Вернуть PEM; секрет GitHub мог быть сохранён как base64 от PEM."""
    try:
        text = (
            private_key_pem.decode("utf-8")
            if isinstance(private_key_pem, bytes)
            else str(private_key_pem)
        ).strip()
    except UnicodeDecodeError as exc:
        raise PermissionsError("приватный ключ App должен быть PEM в UTF-8") from exc
    if not text:
        raise PermissionsError("приватный ключ App пуст")
    if "-----BEGIN" not in text:
        compact = "".join(text.split())
        try:
            decoded = base64.b64decode(
                compact + "=" * (-len(compact) % 4), validate=True
            ).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise PermissionsError(
                "приватный ключ App должен быть PEM или base64 от PEM"
            ) from exc
        text = decoded.strip()
    if "-----BEGIN" not in text or "PRIVATE KEY-----" not in text:
        raise PermissionsError("приватный ключ App не похож на PEM")
    return text


def _b64url(data: bytes) -> str:
    """Base64url без padding — кодирование частей JWT."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _app_jwt(app_id: str, private_key_pem: str) -> str:
    """Подписать RS256 JWT для App authentication.

    Предпочтителен PyJWT: он полностью реализует проверки ключа и кодирование.
    Если его нет, та же подпись RS256 собирается через ``cryptography`` и stdlib.
    Внешний процесс ``openssl`` не используется: так меньше зависимостей среды.
    Если недоступны обе библиотеки, выдаётся понятная ``PermissionsError``.
    """
    app_id = str(app_id).strip()
    if not app_id:
        raise PermissionsError("MANAGE_APP_ID пуст")
    pem = _normalize_private_key(private_key_pem)
    now = int(time.time())
    payload = {"iat": now - 60, "exp": now + 540, "iss": app_id}
    try:
        import jwt  # PyJWT
    except ImportError:
        jwt = None
    if jwt is not None:
        try:
            token = jwt.encode(
                payload,
                pem,
                algorithm="RS256",
                headers={"alg": "RS256", "typ": "JWT"},
            )
        except Exception as exc:  # noqa: BLE001 — ошибка ключа/криптобэкенда
            raise PermissionsError(f"PyJWT не смог подписать RS256 JWT: {exc}") from exc
        return token.decode("ascii") if isinstance(token, bytes) else token

    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
    except ImportError as exc:
        raise PermissionsError(
            "для подписи RS256 JWT нужен PyJWT или cryptography: "
            "pip install -r requirements.txt"
        ) from exc

    header = {"alg": "RS256", "typ": "JWT"}
    encoded_header = _b64url(
        json.dumps(header, separators=(",", ":")).encode("utf-8")
    )
    encoded_payload = _b64url(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    )
    signing_input = f"{encoded_header}.{encoded_payload}".encode("ascii")
    try:
        key = serialization.load_pem_private_key(pem.encode("utf-8"), password=None)
        signature = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    except Exception as exc:  # noqa: BLE001 — ошибка ключа/криптобэкенда
        raise PermissionsError(f"cryptography не смог подписать RS256 JWT: {exc}") from exc
    return f"{encoded_header}.{encoded_payload}.{_b64url(signature)}"


def app_installations(
    app_id: str,
    private_key_pem: str,
    api: Any = None,
) -> list[dict]:
    """Все установки App: ``GET /app/installations`` постранично (per_page=100).

    Одна страница молча теряла бы установку нужной организации, если бы у
    App было больше 100 установок, поэтому идём по всем страницам до
    короткой. ``api`` — необязательная фабрика GitHub-совместимого клиента
    для тестов; она получает JWT как ``token``. По умолчанию используется
    :class:`GitHub`, который ставит ``Authorization: Bearer <JWT>`` и нужный
    ``Accept``.
    """
    token = _app_jwt(app_id, private_key_pem)
    client_factory = GitHub if api is None else api
    client = client_factory(token=token)
    installations: list[dict] = []
    page = 1
    while True:
        data = client.get(f"/app/installations?per_page=100&page={page}") or []
        if not isinstance(data, list):
            raise PermissionsError("GET /app/installations вернул не список")
        installations.extend(data)
        if len(data) < 100:
            return installations
        page += 1


def installation_from_app(installations: list[dict], org: str) -> dict | None:
    """Найти установку этой организации среди установок приложения."""
    wanted = str(org or "").strip().casefold()
    if not wanted:
        return None
    for installation in installations:
        if not isinstance(installation, dict):
            continue
        account = installation.get("account") or {}
        login = account.get("login") if isinstance(account, dict) else None
        if str(login or "").strip().casefold() == wanted:
            return installation
    return None


def _unavailable_installation(reason: str) -> dict[str, Any]:
    """Единый результат, когда карту прав прочитать нельзя."""
    return {
        "permissions": None,
        "source": "unavailable",
        "reason": reason,
        "id": None,
        "account": None,
        "repository_selection": None,
    }


def installation_permissions(
    gh: Any,
    org: str = "",
    app_id: str = "",
    private_key: str = "",
) -> dict[str, Any]:
    """Права установки App по JWT, либо безопасный ``unavailable``.

    ``gh`` остаётся в сигнатуре для обратной совместимости: JWT-запрос не
    использует installation-токен этого клиента. Ошибка этого источника не
    отменяет независимые практические пробы.
    """
    app_id = str(app_id or os.environ.get("MANAGE_APP_ID", "")).strip()
    private_key = private_key or os.environ.get("MANAGE_APP_PRIVATE_KEY", "")
    org = str(org or os.environ.get("GITHUB_REPOSITORY_OWNER", "")).strip()
    if not app_id or not private_key.strip():
        return _unavailable_installation(
            "не заданы MANAGE_APP_ID и MANAGE_APP_PRIVATE_KEY для JWT App"
        )
    try:
        installations = app_installations(app_id, private_key)
    except Exception as exc:  # noqa: BLE001 — диагностика, пробы продолжаются
        return _unavailable_installation(
            f"не удалось прочитать /app/installations через JWT App: {exc}"
        )
    installation = installation_from_app(installations, org)
    if installation is None:
        return _unavailable_installation(
            f"в /app/installations нет установки организации {org or '(org не задан)'}"
        )
    permissions = installation.get("permissions")
    if not isinstance(permissions, dict):
        return _unavailable_installation(
            f"установка организации {org} не содержит карту permissions"
        )
    return {
        "id": installation.get("id"),
        "account": (installation.get("account") or {}).get("login"),
        "repository_selection": installation.get("repository_selection"),
        "permissions": {str(k): str(v) for k, v in permissions.items()},
        "source": "app-jwt",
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
    app_id: str = "",
    private_key: str = "",
    org: str = "",
) -> dict[str, Any]:
    """Собрать отчёт: JWT-карта прав (если доступна) + независимые пробы."""
    required = required_permissions(manifest)
    try:
        installation = installation_permissions(
            gh, org=org, app_id=app_id, private_key=private_key
        )
    except Exception as exc:  # noqa: BLE001 — JWT не должен отменять пробы
        installation = _unavailable_installation(f"ошибка JWT-источника: {exc}")
    granted = installation.get("permissions")
    granted_unknown = granted is None
    if granted_unknown:
        # None ≠ пустая карта: неизвестное право нельзя объявлять отсутствующим,
        # но и «ok» объявлять нельзя: неизвестность = fail-closed (exit 1 без
        # --report), пока JWT-источник не подтвердит права.
        comparison = {
            "ok": False,
            "missing": {},
            "insufficient": {},
            "granted": {},
        }
        unknown_permissions = list(required)
        granted_source = "unavailable"
    else:
        comparison = compare(required, granted)
        unknown_permissions = []
        granted_source = installation.get("source") or "unavailable"

    probe = probe_repo(gh, repo)
    probes_ok = all(status == 200 for status in probe["statuses"].values())
    variables_status = probe["statuses"].get("variables")
    # Успешная проба важнее неполной JWT-карты: Variables там может не отражаться.
    if variables_status == 200:
        comparison["missing"].pop("variables", None)
        comparison["insufficient"].pop("variables", None)
    # Отказ variables — прямой сигнал, что Repository Variables не выдано.
    elif variables_status in (401, 403):
        comparison["insufficient"].pop("variables", None)
        comparison["missing"]["variables"] = "write"

    # Неизвестная карта прав (unavailable) не становится ok даже при зелёных
    # пробах: пробы проверяют три ресурса на одном репо, а не всю карту прав.
    comparison["ok"] = (
        not granted_unknown
        and not comparison["missing"]
        and not comparison["insufficient"]
    )
    return {
        "app": manifest.get("name", "unknown"),
        "installation": {
            "id": installation.get("id"),
            "account": installation.get("account"),
            "repository_selection": installation.get("repository_selection"),
            "repositories_covered": installation_repository_count(gh),
        },
        "required": required,
        "declared": manifest.get("default_permissions") or {},
        "granted_source": granted_source,
        "granted_reason": installation.get("reason"),
        "granted": comparison["granted"],
        "unknown_permissions": unknown_permissions,
        "missing": comparison["missing"],
        "insufficient": comparison["insufficient"],
        "probe": probe,
        "probes_ok": probes_ok,
        "ok": comparison["ok"] and probes_ok,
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
    installation = report.get("installation") or {}
    unknown_granted = report.get("granted_source") == "unavailable"
    lines = [
        f"### Права App `{report.get('app')}` — "
        + ("в порядке ✅" if report.get("ok") else "есть пробелы ❌"),
        "",
        f"- установка: id `{installation.get('id')}`, "
        f"org `{installation.get('account')}`, "
        f"репозиториев покрыто: {installation.get('repositories_covered')}",
        f"- хэш: `{report_hash(report)}`",
    ]
    if unknown_granted:
        lines.append(
            "- права установки не прочитаны (нужен JWT App) — вывод по пробам"
        )
    lines += [
        "",
        "| право | нужно | выдано |",
        "|---|---|---|",
    ]
    required = report.get("required") or {}
    granted = report.get("granted") or {}
    missing = report.get("missing") or {}
    insufficient = report.get("insufficient") or {}
    probe = report.get("probe") or {}
    statuses = probe.get("statuses") or {}
    for name, need in required.items():
        if unknown_granted:
            have, mark = "неизвестно", ""
        elif name not in granted and name == "variables" and statuses.get(name) == 200:
            have, mark = "подтверждено пробой", ""
        else:
            have = granted.get(name, "—")
            mark = "" if level(have) >= level(need) else " ❌"
        lines.append(f"| `{name}` | {need} | {have}{mark} |")
    denied = probe.get("hints") or {}
    if missing or insufficient or denied:
        lines += ["", "**Чего не хватает:**"]
        for name, need in missing.items():
            lines.append(f"- `{name}`: нужно {need} — в UI App: Repository permissions → {name}")
        for name, detail in insufficient.items():
            lines.append(f"- `{name}`: {detail}")
        for name, hint in denied.items():
            lines.append(f"- проба `{name}` отказана: {hint}")
        lines += ["", "Права App меняются только руками в UI GitHub."]
    return "\n".join(lines)


def list_issue_comments(gh: Any, repo: str, number: int) -> list[dict]:
    """Все комментарии issue постранично (per_page=100).

    Дневник растёт: один комментарий на каждое изменение отчёта. Без
    пагинации последний маркер мог оказаться на второй странице, и дедуп
    публиковал бы дубликат того же отчёта.
    """
    comments: list[dict] = []
    page = 1
    while True:
        chunk = (
            gh.get(
                f"/repos/{repo}/issues/{number}/comments"
                f"?per_page=100&page={page}"
            )
            or []
        )
        if not isinstance(chunk, list):
            raise PermissionsError(
                f"GET comments {repo}#{number} вернул не список"
            )
        comments.extend(item for item in chunk if isinstance(item, dict))
        if len(chunk) < 100:
            return comments
        page += 1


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
        comments = list_issue_comments(gh, repo, number)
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


def validate_owner(value: str, flag: str) -> str:
    """Проверить org/owner: непустой GitHub-login без пробелов и слэшей."""
    text = str(value or "").strip()
    if not OWNER_RE.fullmatch(text):
        raise PermissionsError(
            f"{flag} {value!r}: ожидается имя организации/владельца GitHub"
        )
    return text


def validate_repo(value: str, flag: str = "--repo") -> str:
    """Проверить owner/repo: ровно два непустых сегмента GitHub-формата."""
    text = str(value or "").strip()
    owner, sep, name = text.partition("/")
    if (
        not sep
        or "/" in name
        or not OWNER_RE.fullmatch(owner)
        or not REPO_NAME_RE.fullmatch(name)
        or name in (".", "..")
    ):
        raise PermissionsError(f"{flag} {value!r}: ожидается owner/repo")
    return text


def parse_post_to(value: str) -> tuple[str, int]:
    """Разобрать --post-to owner/repo#number и провалидировать обе части."""
    text = str(value or "").strip()
    target, sep, number = text.partition("#")
    if not sep or not number.isdigit() or int(number) <= 0:
        raise PermissionsError(
            f"--post-to {value!r}: ожидается owner/repo#number (number > 0)"
        )
    return validate_repo(target, "--post-to"), int(number)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="app_permissions",
        description="Проверка фактических прав Admin App по манифесту",
    )
    parser.add_argument("--manifest", default=DEFAULT_MANIFEST)
    parser.add_argument("--repo", default=DEFAULT_REPO, help="репо для практических проб")
    parser.add_argument(
        "--app-id",
        default=os.environ.get("MANAGE_APP_ID", ""),
        help="App ID для JWT (по умолчанию MANAGE_APP_ID)",
    )
    parser.add_argument(
        "--private-key",
        default=os.environ.get("MANAGE_APP_PRIVATE_KEY", ""),
        help="PEM или base64 PEM для JWT (по умолчанию MANAGE_APP_PRIVATE_KEY)",
    )
    parser.add_argument(
        "--org",
        default=os.environ.get("GITHUB_REPOSITORY_OWNER") or "free-autonomy-harness",
        help="организация, установку которой нужно найти",
    )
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
    # Валидация координат до любых API-запросов: кривой --repo/--org/--post-to
    # иначе ушёл бы в GitHub как битый URL или молча не туда.
    try:
        validate_repo(args.repo)
        validate_owner(args.org, "--org")
        post_to = parse_post_to(args.post_to) if args.post_to else None
    except PermissionsError as exc:
        print(f"app_permissions: ошибка: {exc}", file=sys.stderr)
        return 1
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
        report = build_report(
            gh,
            manifest,
            repo=args.repo,
            app_id=args.app_id,
            private_key=args.private_key,
            org=args.org,
        )
    except PermissionsError as exc:
        print(f"app_permissions: ошибка: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"app_permissions: ошибка: {exc}", file=sys.stderr)
        return 1

    if report.get("granted_source") == "unavailable":
        reason = report.get("granted_reason") or "причина не указана"
        print(f"app_permissions: JWT-источник недоступен: {reason}", file=sys.stderr)

    if args.out:
        Path(args.out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    if not args.quiet:
        print(format_report(report))
    if post_to:
        target, number = post_to
        try:
            action = post_report_to_issue(gh, target, number, report)
        except Exception as exc:  # noqa: BLE001
            print(f"app_permissions: не удалось опубликовать отчёт: {exc}", file=sys.stderr)
            return 1
        print(f"app_permissions: дневник: {action}")
    if not report.get("ok") and not args.report:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
