#!/usr/bin/env python3
"""A5: создание репозитория в org от Manage Admin App (CLI manage-settings).

Библиотека создания репо живёт в core (`scripts/repo_new.py`, там же и её
тесты). Этот CLI её не дублирует: workflow чекаутит core в `core-checkout`,
а скрипт подключает библиотеку по `--core-scripts`
(sys.path.insert + import repo_new; нет файла — понятная ошибка).

Режимы:
- `--mode test` — смоук создания: репо `harness-test-<UTC-timestamp>` создаётся
  (private), получает 3 лейбла, переменную HARNESS_TARGET и issue, затем
  удаляется тем же токеном (DELETE /repos/{full}). Любая ошибка — exit 1.
- `--mode create` — рабочее репо под задачу: валидация имени, создание,
  план из plan_repo_bootstrap (печатается в лог), применение settings/
  initial_commit (README.md через Contents API — создаёт default-ветку
  пустого репо; без неё protection/Pages дают 404 «Branch not found»),
  labels/variables и первое issue. Репо не удаляется.
  Повторный запуск идемпотентен: 422 «name already exists» не ошибка —
  проверяем, что существующий репо наш (владелец/имя совпадают, иначе
  fail-closed), пишем `repo already exists, continuing with idempotent
  settings` и догоняем настройки (settings/homepage/Pages/labels/
  variables) без перезаписи чужого кода: initial_commit не трогаем, если
  в репо уже есть ветки. В результате `repo_status` различает
  created/exists. Первое issue
  создаётся в очереди harness (core), а не в новом репо: target-репо
  содержит только код/PR/SPEC, задачи живут в core
  (`<org>/fah-core` — дефолт плана).
  `--template leaf` — служебный лист (хроника, интеграции): репо public с
  auto_init (default-ветка с README) + Pages «Deploy from a branch»
  (main, /). Без первого issue, без target-лейблов/variables и без
  манифеста target'а; alias необязателен, `--private` игнорируется (лист
  публичный).
- `--mode delete` — удаление репо по имени (чистка сирот, например
  `harness-test-*`, оставшихся после упавшего смоука). Требует
  Administration: write.

Homepage (P4.4) — единый контракт с core: ссылка на GitHub Pages
`pages_homepage(org, name)` (URL по ИМЕНИ репо, не alias) вычисляется
только core-хелпером из подключённого checkout; при создании репо уходит
в тело create_repo, у уже существующего — догоняется core-хелпером
`GitHub.ensure_homepage` (идемпотентно, сравнение с точностью до
завершающего `/`). Ошибки API из хелпера пробрасываются — неуспех не
маскируется под success; пустой homepage (owner неизвестен) — URL не
выдумывается, поле просто не шлётся.

Terminal give-up (`--mode create`): если передан `--issue` (очередь в
`--issue-repo`, по умолчанию `<org>/fah-core`), перед СОЗДАНИЕМ репо
fail-closed проверяются лейблы этой issue — `harness:give-up` означает
осознанный отказ задачи, и репозиторий не создаётся (и никакие настройки не
применяются). Непрочитанные/неожиданные лейблы — тоже отказ. Режимы
test/delete гард намеренно не применяют: смоук эфемерен и не связан с
задачей, а delete — чистка сирот, которая должна работать и для сданных
задач.

Токен — env `GH_TOKEN` (App-токен из шага «Admin App token» workflow
repo-new): нужны Administration: write (репо, лейблы, удаление) и
Issues: write (создание issue). Переменные репо требуют отдельного
репозиторного права Variables — они fail-soft (пропуск с причиной), а
недостающее право рапортует `manage / app-permissions`. Результат
дублируется в файл `--out` (bootstrap-result.json) для артефакта workflow.
Только stdlib.
"""
from __future__ import annotations

import argparse
import inspect
import json
import os
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_CORE_SCRIPTS = "core-checkout/scripts"
DEFAULT_OUT = "bootstrap-result.json"

# Смоук-режим: небольшие набор из LABELS библиотеки, а не все 10.
TEST_LABEL_NAMES = ("harness:task", "harness:backlog", "harness:active")
TEST_ISSUE_TITLE = "Harness: тест создания репо"
TEST_ISSUE_BODY = (
    "Смоук-тест workflow `manage / repo-new` (mode=test).\n\n"
    "Репозиторий будет удалён этим же запуском; проверяются шаги:\n"
    "создание репо, лейблы, переменная HARNESS_TARGET, issue.\n"
)
TEST_DESCRIPTION = (
    "free-autonomy-harness: смоук-тест создания репо (удалится автоматически)"
)

# Terminal-лейбл safe exit (#200): queue-issue с этим лейблом не должна
# порождать репозиторий (зеркальнo scripts/kernel_merge.py:GIVE_UP_LABEL).
GIVE_UP_LABEL = "harness:give-up"
DEFAULT_ISSUE_REPO_NAME = "fah-core"

_TRUTHY = {"1", "true", "yes", "on", "y"}
_FALSY = {"0", "false", "no", "off", "n", ""}


class BootstrapError(RuntimeError):
    """Ошибка CLI: конфигурация, --core-scripts или шаг создания репо."""


# ------------------------------------------------------------------ options
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="repo_bootstrap",
        description="Создание репозитория в org от Manage Admin App (A5)",
    )
    parser.add_argument(
        "--mode",
        choices=("test", "create", "delete"),
        required=True,
        help="test — смоук с удалением; create — репо под задачу; delete — удалить репо",
    )
    parser.add_argument(
        "--org",
        default="",
        help="организация (по умолчанию — GITHUB_REPOSITORY_OWNER из Actions)",
    )
    parser.add_argument(
        "--core-scripts",
        default=DEFAULT_CORE_SCRIPTS,
        help="каталог scripts из checkoutа core (по умолчанию core-checkout/scripts)",
    )
    parser.add_argument(
        "--out",
        default=DEFAULT_OUT,
        help="куда писать JSON-результат для артефакта workflow",
    )
    parser.add_argument("--name", default="", help="имя репозитория (mode=create)")
    parser.add_argument("--alias", default="", help="target alias задачи (mode=create)")
    parser.add_argument(
        "--description",
        default="",
        help="описание репозитория (mode=create; пусто — шаблон из core)",
    )
    parser.add_argument(
        "--template",
        default="",
        help=(
            "тип репо (mode=create, обязателен, без default — #228): "
            "vite — target-репо под задачу; "
            "leaf — служебный лист (public + Pages «Deploy from a branch»)"
        ),
    )
    parser.add_argument(
        "--private",
        default="false",
        help="true/false (mode=create; в workflow приходит строкой)",
    )
    parser.add_argument(
        "--issue",
        type=int,
        default=0,
        help="номер queue-issue задачи (mode=create): перед созданием "
             "проверяется отсутствие лейбла harness:give-up; 0 = не проверять",
    )
    parser.add_argument(
        "--issue-repo",
        default="",
        help="owner/repo queue-issue (пусто = <org>/fah-core; "
             "имеет смысл только вместе с --issue)",
    )
    return parser.parse_args(argv)


def parse_private(value: str) -> bool:
    """`--private` приходит строкой (boolean-инпут Actions → 'true'/'false')."""
    normalized = str(value or "").strip().lower()
    if normalized in _TRUTHY:
        return True
    if normalized in _FALSY:
        return False
    raise BootstrapError(f"invalid --private {value!r}: ожидается true/false")


def default_org() -> str:
    """Org по умолчанию из окружения Actions (github.repository_owner)."""
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "").strip()
    if owner:
        return owner
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    return repo.split("/", 1)[0] if "/" in repo else ""


def resolve_org(args: argparse.Namespace) -> str:
    org = str(args.org or "").strip() or default_org()
    if not org:
        raise BootstrapError(
            "--org не задан: передайте --org (в workflow — github.repository_owner)"
        )
    return org


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


# ------------------------------------------------------------------- import
def load_repo_module(core_scripts: str | os.PathLike[str]) -> Any:
    """Подключить библиотеку core: sys.path.insert + import repo_new.

    `core_scripts` — каталог scripts из checkoutа core (в workflow —
    core-checkout/scripts). Нет repo_new.py — BootstrapError с подсказкой.
    """
    path = Path(core_scripts).expanduser()
    file = path / "repo_new.py"
    if not file.is_file():
        raise BootstrapError(
            f"не найден {file}: --core-scripts должен указывать на каталог "
            "scripts репозитория core (в workflow core чекаутится в core-checkout)"
        )
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
    try:
        import repo_new  # подключение в рантайме по --core-scripts
    except ImportError as exc:  # pragma: no cover — файл есть, но не импортируется
        raise BootstrapError(f"{file} найден, но не импортируется: {exc}") from exc
    return repo_new


# -------------------------------------------------------------------- modes
def supports_pages_homepage(rn: Any) -> bool:
    """Есть ли в библиотеке core хелпер `pages_homepage`.

    Homepage репо — это Pages URL по ИМЕНИ репо (`pages_homepage(org, name)`),
    единственный формат живёт в core. Bootstrap свою формулу не имеет:
    без хелпера пришлось бы выдумывать URL — fail-closed.
    """
    return callable(getattr(rn, "pages_homepage", None))


def supports_ensure_homepage(gh: Any) -> bool:
    """Есть ли у клиента core идемпотентный `ensure_homepage`.

    Старый клиент без `ensure_homepage` не может догнать homepage у уже
    существующего репо по каноничной схеме (чтение → сравнение с точностью
    до завершающего `/` → PATCH только при расхождении) — падаем с понятной
    ошибкой, а не пишем свой второй механизм.
    """
    return callable(getattr(gh, "ensure_homepage", None))


def supports_issue_repo(rn: Any) -> bool:
    """Поддерживает ли библиотека core параметр `issue_repo` в плане.

    Старый checkout core (без параметра) создал бы issue в target-репо —
    тот самый живой баг. Тогда падаем с понятной ошибкой, а не молча.
    """
    try:
        params = inspect.signature(rn.plan_repo_bootstrap).parameters
    except (TypeError, ValueError):  # pragma: no cover — экзотическая функция
        return False
    if "issue_repo" in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def supports_initial_commit(rn: Any) -> bool:
    """Умеет ли библиотека core создавать initial commit через Contents API.

    Старый checkout core без `create_initial_commit` оставил бы репо из
    mode=create пустым: ни одной ветки нет, поэтому protection и Pages
    получают 404 «Branch not found», а агент не может checkoutнуть base
    SHA (тот самый живой баг). Падаем с понятной ошибкой, а не молча.
    """
    return callable(getattr(rn, "create_initial_commit", None))


def supports_leaf_template(rn: Any) -> bool:
    """Умеет ли библиотека core шаблон `leaf` (служебный лист).

    Старый checkout core не знает шаблона leaf и молча построил бы vite-план
    (target-репо с issue и лейблами) — ровно то, чего лист не должен иметь.
    Тогда падаем с понятной ошибкой, а не создаём не то репо.
    """
    return str(getattr(rn, "TEMPLATE_LEAF", "")) == "leaf"


def supports_auto_init(rn: Any) -> bool:
    """Умеет ли клиент core создавать репо с auto_init (default-ветка сразу).

    Leaf-репо требует auto_init: без него репо пустое и Pages «Deploy from
    a branch» не включается (ветки нет). Старый checkout core — понятная
    ошибка, а не молчаливый пустой лист.
    """
    try:
        params = inspect.signature(rn.GitHub.create_repo).parameters
    except (AttributeError, TypeError, ValueError):  # pragma: no cover
        return False
    if "auto_init" in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def supports_pages_branch(gh: Any) -> bool:
    """Есть ли у клиента core включение Pages «Deploy from a branch»."""
    return callable(getattr(gh, "enable_pages_from_branch", None))


# ------------------------------------------------------------------ exists
def repo_exists_error(exc: Exception) -> bool:
    """Похоже ли исключение на 422 «name already exists» от GitHub.

    POST /orgs/{org}/repos для занятого имени отвечает 422 с телом
    `{"message": "Repository creation failed.", "errors": [{"field":
    "name", "message": "name already exists on this account"}]}`. Прочие
    422 (невалидное имя и т.п.) к этому случаю не относятся — их
    пробрасываем, чтобы не «продолжать настройки» у несуществующего репо.
    """
    if int(getattr(exc, "status", 0) or 0) != 422:
        return False
    body = str(getattr(exc, "body", "") or str(exc)).lower().replace("_", " ")
    return "already exist" in body


def verify_existing_repo(
    gh: Any, org: str, name: str, full_name: str
) -> dict[str, Any]:
    """Убедиться, что репо из 422-exists — ожидаемый target, а не чужой.

    422 «name already exists» приходит и когда имя занято репозиторием
    другого владельца (в аккаунте пользователя) — тогда продолжать
    настройки нельзя: можно перезаписать чужой репо. Fail-closed:
    сверяем owner.login и name с ожидаемыми, иначе BootstrapError.
    Возвращает payload репозитория (для homepage/веток).
    """
    try:
        repo = gh.get_repo(full_name) or {}
    except Exception as exc:  # noqa: BLE001 — 404 и любая ошибка чтения
        raise BootstrapError(
            f"{full_name}: GitHub ответил 422 «name already exists», но "
            f"репозиторий не читается ({str(exc)[:200]}) — имя занято не "
            "нашим target'ом или токену он не виден; fail-closed, чужой "
            "репозиторий не трогаем"
        ) from exc
    owner = str((repo.get("owner") or {}).get("login") or "").strip()
    actual_name = str(repo.get("name") or "").strip()
    if not owner:
        raise BootstrapError(
            f"{full_name}: 422 «name already exists», но ответ API без "
            "owner — не можем подтвердить, что это наш target; fail-closed"
        )
    if owner.lower() != org.lower() or (
        actual_name and actual_name.lower() != name.lower()
    ):
        raise BootstrapError(
            f"{full_name}: 422 «name already exists», но существующий "
            f"репозиторий — {owner}/{actual_name or '?'}, ожидался "
            f"{full_name}; fail-closed, чужой репозиторий не перезаписываем"
        )
    return repo


def repo_has_branches(gh: Any, full_name: str) -> bool | None:
    """Есть ли в репо хотя бы одна ветка (None — проверить не удалось)."""
    path = f"/repos/{full_name}/branches?per_page=1"
    try:
        getter = getattr(gh, "get", None)
        if callable(getter):
            branches = getter(path)
        else:  # клиент без get() — универсальный request()
            branches = gh.request("GET", path)
    except Exception:  # noqa: BLE001 — проверка не критична (см. политику ниже)
        return None
    if isinstance(branches, list):
        return bool(branches)
    return None


def initial_commit_skip_reason(gh: Any, full_name: str) -> str:
    """Причина не трогать initial_commit в уже существующем репо ('' — можно).

    Пустой репо (ни одной ветки) — дописываем README, как при создании.
    Есть ветки — значит, в репо уже лежит чужой код: Contents API без sha
    вернул бы 422 (sha wasn't supplied), с sha перезаписал бы чужой
    README. Поэтому пропуск; не удалось проверить ветки — тоже пропуск
    (fail-safe: лучше не создать README, чем затереть код).
    """
    has_branches = repo_has_branches(gh, full_name)
    if has_branches is False:
        return ""
    if has_branches is None:
        return "skipped: repo already exists (branches unknown)"
    return "skipped: repo already exists"


def put_variable_soft(
    gh: Any,
    full_name: str,
    name: str,
    value: str,
    state: dict[str, Any],
) -> str:
    """Поставить переменную репо; нет права Variables — не фатально.

    Переменные репо (`/repos/{owner}/{repo}/actions/variables`) требуют
    репозиторного права **Variables**, а не Actions. Пока оно не выдано App,
    bootstrap продолжает: target и так передаётся в workflow как input, а
    недостающее право рапортует manage / app-permissions (без вопросов
    владельцу). Результат: 'created'/'updated' либо 'skipped: <причина>'.
    """
    try:
        return str(gh.put_repo_variable(full_name, name, value))
    except Exception as exc:  # noqa: BLE001 — переменная не критична
        message = str(exc)[:200]
        state.setdefault("variable_errors", []).append({"name": name, "error": message})
        print(
            f"repo_bootstrap: переменная {name} пропущена (нет права Variables): {message}",
            file=sys.stderr,
        )
        return f"skipped: {message[:120]}"


def resolve_issue_ref(args: argparse.Namespace, org: str) -> tuple[str, int]:
    """(issue_repo, issue_number) из аргументов; (…, 0) — issue не задана.

    `--issue-repo` без `--issue` и отрицательный номер — BootstrapError:
    молча игнорировать заданный репозиторий нельзя.
    """
    number = int(getattr(args, "issue", 0) or 0)
    explicit_repo = str(getattr(args, "issue_repo", "") or "").strip()
    if number < 0:
        raise BootstrapError("--issue не может быть отрицательным")
    if explicit_repo and not number:
        raise BootstrapError("--issue-repo задан без --issue")
    if explicit_repo and (
        len(explicit_repo.split("/")) != 2 or not all(explicit_repo.split("/"))
    ):
        raise BootstrapError(
            f"--issue-repo {explicit_repo!r} некорректен (ожидается owner/repo)"
        )
    repo = explicit_repo or f"{org}/{DEFAULT_ISSUE_REPO_NAME}"
    return repo, number


def _label_names(raw_labels: Any) -> list[str]:
    names: list[str] = []
    if not isinstance(raw_labels, list):
        return names
    for item in raw_labels:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
        elif isinstance(item, str):
            name = item.strip()
        else:
            continue
        if name:
            names.append(name)
    return names


def check_issue_not_given_up(gh: Any, issue_repo: str, issue_number: int) -> list[str]:
    """Fail-closed: у queue-issue нет terminal-лейбла ``harness:give-up``.

    Номер 0 — проверять нечего (возвращаем []). Любая ошибка чтения или
    payload без списка labels — BootstrapError: создавать репо под задачу,
    чьё состояние неизвестно, нельзя. Возвращает имена лейблов issue.
    """
    if not issue_number:
        return []
    path = f"/repos/{issue_repo}/issues/{issue_number}"
    try:
        getter = getattr(gh, "get", None)
        issue = getter(path) if callable(getter) else gh.request("GET", path)
    except Exception as exc:  # noqa: BLE001 — fail-closed при любой ошибке чтения
        raise BootstrapError(
            f"terminal give-up: не удалось прочитать лейблы issue "
            f"{issue_repo}#{issue_number} ({str(exc)[:200]}) — fail-closed, "
            "репозиторий не создаём"
        ) from exc
    if not isinstance(issue, dict) or not isinstance(issue.get("labels"), list):
        raise BootstrapError(
            f"terminal give-up: GitHub вернул неожиданный payload issue "
            f"{issue_repo}#{issue_number} (нет списка labels) — fail-closed, "
            "репозиторий не создаём"
        )
    names = _label_names(issue.get("labels"))
    if GIVE_UP_LABEL.lower() in {name.lower() for name in names}:
        raise BootstrapError(
            f"issue {issue_repo}#{issue_number} помечена {GIVE_UP_LABEL!r} "
            "(terminal give-up) — создание репозитория запрещено"
        )
    return names


def run_test(
    args: argparse.Namespace, gh: Any, rn: Any, state: dict[str, Any]
) -> dict[str, Any]:
    """Смоук: создать репо, накатить минимум настроек, удалить. → чеклист.

    Упали в середине (нет права, API 403) — всё равно удаляем репо тем же
    Administration-токеном: в org не должно оставаться сирот harness-test-*.
    """
    org = resolve_org(args)
    name = rn.validate_repo_name(f"harness-test-{utc_stamp()}")
    full_name = f"{org}/{name}"
    state["repo"] = full_name

    try:
        gh.create_repo(name, description=TEST_DESCRIPTION, private=True, org=org)
        state["created"] = True

        catalog = {item["name"]: item for item in getattr(rn, "LABELS", [])}
        labels: list[str] = []
        for label_name in TEST_LABEL_NAMES:
            item = catalog.get(label_name, {"color": "ededed", "description": ""})
            gh.ensure_label(
                full_name, label_name, item["color"], item.get("description", "")
            )
            labels.append(label_name)
        state["labels"] = labels

        variable_result = put_variable_soft(
            gh, full_name, "HARNESS_TARGET", full_name, state
        )
        state["variable"] = variable_result in ("created", "updated")

        issue = gh.create_issue(full_name, TEST_ISSUE_TITLE, TEST_ISSUE_BODY)
        number = int(issue.get("number") or 0)
        state["issue"] = number
    except Exception:
        # Чистим обязательно: исключение пробрасывается дальше (exit 1),
        # но сироты в org остаться не должны.
        try:
            delete_repo(gh, full_name)
            state["deleted_on_error"] = True
        except Exception as cleanup_error:  # noqa: BLE001
            state["deleted_on_error"] = False
            state["cleanup_error"] = str(cleanup_error)[:300]
        raise

    delete_repo(gh, full_name)
    state["deleted"] = True
    return {
        "created": True,
        "labels": labels,
        "variable": state["variable"],
        "issue": number,
        "deleted": True,
        "repo": full_name,
    }


def run_create(
    args: argparse.Namespace, gh: Any, rn: Any, state: dict[str, Any]
) -> dict[str, Any]:
    """Рабочий режим: создать репо под задачу по плану из core. Не удалять.

    Первое issue уходит в очередь harness (core), а не в новый target-репо:
    target содержит код/PR/SPEC, задачи — только core. Репо очереди задаёт
    сам план core (дефолт `<org>/fah-core`), а apply_plan берёт его из
    шага `first_issue` (`step["repo"]`).

    `--template leaf` — служебный лист (хроника, интеграции): репо public с
    auto_init (default-ветка с README) + Pages «Deploy from a branch»
    (main, /). Ни первого issue, ни target-лейблов/variables, ни манифеста
    target'а; alias необязателен, `--private` игнорируется (лист публичный).

    Идемпотентность: если репо уже существует (422 «name already exists»),
    это не ошибка — verify_existing_repo подтверждает, что owner/name наши
    (иначе fail-closed), и применяются только идемпотентные шаги настроек.
    initial_commit не накатывается на репо с ветками (чужой README не
    перезаписываем); `repo_status` в результате — created/exists.
    """
    org = resolve_org(args)
    # Terminal give-up — ДО создания репо и любых настроек: сдавшаяся
    # задача не порождает репозиторий. Fail-closed на ошибке чтения.
    issue_repo_ref, issue_number_ref = resolve_issue_ref(args, org)
    if issue_number_ref:
        check_issue_not_given_up(gh, issue_repo_ref, issue_number_ref)
        state["give_up_checked_issue"] = f"{issue_repo_ref}#{issue_number_ref}"
    if not str(args.name or "").strip():
        raise BootstrapError("--name обязателен в --mode create")
    # #228: template только явный, без default; unknown/missing — fail-closed
    # ДО плана и любых create/delete мутаций.
    template = str(args.template or "").strip()
    if template not in ("vite", "leaf"):
        raise BootstrapError(
            f"--template обязателен в --mode create: 'vite' или 'leaf', "
            f"получено {template!r}"
        )
    alias = str(args.alias or "").strip()
    if template != "leaf" and not alias:
        raise BootstrapError("--alias обязателен в --mode create")
    name = rn.validate_repo_name(args.name)
    private = parse_private(args.private)
    if not supports_pages_homepage(rn):
        raise BootstrapError(
            "устаревший checkout core: scripts/repo_new.py без pages_homepage — "
            "обновите core, иначе homepage уйдёт в чужом формате"
        )

    if template == "leaf":
        # Лист: проверки старого core — свои (issue_repo/initial_commit
        # листу не нужны, зато нужны auto_init и шаг Pages).
        if not supports_leaf_template(rn):
            raise BootstrapError(
                "устаревший checkout core: scripts/repo_new.py без шаблона "
                "leaf — обновите core, иначе создался бы target-репо "
                "(с issue и лейблами) вместо служебного листа"
            )
    else:
        if not supports_issue_repo(rn):
            raise BootstrapError(
                "устаревший checkout core: scripts/repo_new.py без параметра "
                "issue_repo — обновите core, иначе задача снова уйдёт в target-репо"
            )
        if not supports_initial_commit(rn):
            raise BootstrapError(
                "устаревший checkout core: scripts/repo_new.py без функции "
                "create_initial_commit — обновите core, иначе репо останется "
                "пустым (без default-ветки: protection/Pages → 404 «Branch not "
                "found»)"
            )
    plan = rn.plan_repo_bootstrap(name, org=org, alias=alias, template=template)
    full_name = plan["full_name"]
    plan_steps = [step["id"] for step in plan["steps"]]
    plan_template = str(plan.get("template") or "")
    if template == "leaf" and plan_template != "leaf":
        raise BootstrapError(
            "план core без шаблона leaf — обновите checkout core, иначе "
            "создался бы target-репо вместо служебного листа"
        )
    if plan_template == "leaf":
        if "pages_branch" not in plan_steps:
            raise BootstrapError(
                "план core без шага pages_branch — обновите checkout core, "
                "иначе Pages листа не включатся"
            )
        if not supports_auto_init(rn):
            raise BootstrapError(
                "устаревший checkout core: scripts/repo_new.py без auto_init в "
                "create_repo — обновите core, иначе лист останется без "
                "default-ветки (Pages «Deploy from a branch» не включается)"
            )
        if not supports_pages_branch(gh):
            raise BootstrapError(
                "устаревший checkout core: scripts/repo_new.py без метода "
                "enable_pages_from_branch — обновите core, иначе Pages листа "
                "не включатся"
            )
        private = False  # лист публичный: его содержимое смотрит Pages
    elif "initial_commit" not in plan_steps:
        raise BootstrapError(
            "план core без шага initial_commit — обновите checkout core, "
            "иначе репо останется без default-ветки (protection/Pages → "
            "404 «Branch not found»)"
        )
    state["repo"] = full_name
    state["plan_steps"] = plan_steps

    # План — человеку в лог workflow; stdout остаётся машинным JSON-результатом.
    print("--- bootstrap plan ---", file=sys.stderr)
    print(json.dumps(plan, ensure_ascii=False, indent=2), file=sys.stderr)

    # create_repo в плане описан без флага private (его задаёт CLI), поэтому
    # описание берём из плана, а создание делаем сами.
    description = str(args.description or "").strip() or str(
        plan["steps"][0]["description"]
    )
    create_step = next(
        (step for step in plan["steps"] if step["id"] == "create_repo"), {}
    )
    auto_init = bool(create_step.get("auto_init"))
    # P4.4: homepage — Pages URL по ИМЕНИ репо из core-хелпера; свой формат
    # здесь не изобретаем (alias и чужой формат в URL не попадают; пустой
    # owner → "", URL не выдумываем).
    homepage = str(rn.pages_homepage(org, name) or "").strip()
    # Идемпотентность: 422 «name already exists» — не failure. Повторный
    # `manage / repo-new` для того же target'а должен догнать настройки у
    # уже существующего репо, а не падать. Чужой репо (другой владелец/
    # имя) — fail-closed в verify_existing_repo.
    created = True
    repo: dict[str, Any] = {}
    try:
        if auto_init:
            gh.create_repo(
                name, description=description, private=private, org=org,
                auto_init=True, homepage=homepage,
            )
        else:
            gh.create_repo(
                name, description=description, private=private, org=org,
                homepage=homepage,
            )
    except Exception as exc:  # noqa: BLE001 — различаем только 422 exists
        if not repo_exists_error(exc):
            raise
        verify_existing_repo(gh, org, name, full_name)
        created = False
        print(
            "repo_bootstrap: repo already exists, continuing with idempotent "
            f"settings ({full_name})",
            file=sys.stderr,
        )
    repo_status = "created" if created else "exists"
    state["repo_status"] = repo_status
    state["repo_created"] = created

    # homepage задаётся при создании; у существующего репо его догоняет
    # core-хелпер ensure_homepage (чтение → сравнение с точностью до
    # завершающего `/` → PATCH только при расхождении). Ошибки API из
    # хелпера пробрасываются — неуспех не маскируется под exists/updated.
    homepage_result: str | None = None
    if not created and homepage:
        if not supports_ensure_homepage(gh):
            raise BootstrapError(
                "устаревший checkout core: клиент GitHub без ensure_homepage — "
                "обновите core, иначе homepage существующего репо не догнать"
            )
        homepage_result = str(gh.ensure_homepage(full_name, homepage))
        print(
            f"repo_bootstrap: homepage {homepage_result} ({full_name}) → {homepage}",
            file=sys.stderr,
        )
    elif not created:
        # pages_homepage вернул пусто (owner неизвестен) — URL не выдумываем.
        print(
            "repo_bootstrap: homepage пропущен — pages_homepage вернул пусто "
            "(owner неизвестен)",
            file=sys.stderr,
        )
    if homepage_result:
        state["homepage"] = homepage_result

    include_initial_commit = "initial_commit" in plan_steps
    skipped_initial_commit = ""
    if include_initial_commit and not created:
        skipped_initial_commit = initial_commit_skip_reason(gh, full_name)
        if skipped_initial_commit:
            include_initial_commit = False
            print(
                f"repo_bootstrap: initial_commit {skipped_initial_commit} "
                f"({full_name}) — чужой код не перезаписываем",
                file=sys.stderr,
            )

    applied = apply_plan(
        gh,
        plan,
        state,
        include_initial_commit=include_initial_commit,
        rn=rn,
    )
    if skipped_initial_commit:
        applied["initial_commit"] = skipped_initial_commit
    state["labels"] = [item["name"] for item in applied["labels"]]
    state["variables"] = [item["name"] for item in applied["variables"]]
    state["issue"] = applied["issue"]
    state["issue_repo"] = applied["issue_repo"]
    state["initial_commit"] = applied["initial_commit"]
    if applied.get("pages"):
        state["pages"] = applied["pages"]
    result = {
        "repo": full_name,
        "repo_status": repo_status,
        "issue": applied["issue"],
        "issue_repo": applied["issue_repo"],
        "plan_steps": plan_steps,
        "initial_commit": applied["initial_commit"],
    }
    if applied.get("pages"):
        result["pages"] = applied["pages"]
    if homepage_result:
        result["homepage"] = homepage_result
    if state.get("give_up_checked_issue"):
        result["give_up_checked_issue"] = state["give_up_checked_issue"]
    return result


def run_delete(
    args: argparse.Namespace, gh: Any, rn: Any, state: dict[str, Any]
) -> dict[str, Any]:
    """Удалить репо по имени (чистка сирот: смоук-тесты, эксперименты).

    Нужно право administration: write (тот же Admin App). Имя можно дать
    с префиксом org/ — префикс отбрасывается, org берётся из --org.
    """
    org = resolve_org(args)
    name = str(args.name or "").strip()
    if not name:
        raise BootstrapError("--name обязателен в --mode delete")
    if "/" in name:
        name = name.split("/", 1)[1]
    full_name = f"{org}/{name}"
    state["repo"] = full_name
    delete_repo(gh, full_name)
    state["deleted"] = True
    return {"repo": full_name, "deleted": True}


def apply_plan(
    gh: Any,
    plan: dict[str, Any],
    state: dict[str, Any] | None = None,
    include_initial_commit: bool = False,
    rn: Any = None,
) -> dict[str, Any]:
    """Применить план (кроме шага create_repo — репо создан выше).

    Порядок как в плане: settings → initial_commit → pages_branch → labels
    → variables → first_issue. `initial_commit` применяется только с флагом
    `include_initial_commit=True` (mode=create): README.md через Contents
    API создаёт default-ветку пустого репо — без неё protection и Pages
    получают 404 «Branch not found». В mode=test флаг не ставится, README
    не создаётся. Функция берётся из подключённой библиотеки core (`rn`);
    нет её или шага в плане — BootstrapError (старый checkout, fail-closed).

    `pages_branch` (шаблон leaf) — Pages «Deploy from a branch»: ветка и
    путь из шага; клиент core умеет `enable_pages_from_branch`, нет —
    BootstrapError (старый checkout, fail-closed).

    Переменные — fail-soft: нет права Variables → пропуск с причиной
    (bootstrap не падает, недостающее право рапортует app-permissions).

    Issue создаётся в репо из шага `first_issue` (`step["repo"]`) — это
    очередь harness (core), а не новый target-репо: target содержит только
    код/PR/SPEC, задачи — только core. Fallback на target full_name —
    только для старых планов без поля `repo` в шаге. Плана без issue
    (служебный лист) — issue не создаётся вовсе.

    Возвращает applied-сводку с initial_commit ('created'/'exists'),
    результатами, номером issue, репо задачи и результатом Pages.
    """
    state = state if state is not None else {}
    full_name = plan["full_name"]
    for step in plan["steps"]:
        if step["id"] == "settings":
            gh.patch(f"/repos/{full_name}", step["settings"])
    initial_commit: str | None = None
    if include_initial_commit:
        step = next(
            (s for s in plan.get("steps", []) if s.get("id") == "initial_commit"),
            None,
        )
        if step is None:
            raise BootstrapError(
                "в плане core нет шага initial_commit: репо останется без "
                "default-ветки (protection/Pages → 404 «Branch not found») — "
                "обновите checkout core"
            )
        if not callable(getattr(rn, "create_initial_commit", None)):
            raise BootstrapError(
                "устаревший checkout core: scripts/repo_new.py без функции "
                "create_initial_commit — обновите core, иначе репо останется "
                "без default-ветки"
            )
        initial_commit = str(rn.create_initial_commit(gh, full_name, step))
    pages: str | None = None
    pages_step = next(
        (s for s in plan.get("steps", []) if s.get("id") == "pages_branch"), None
    )
    if pages_step is not None:
        source = pages_step.get("source") or {}
        branch = str(source.get("branch") or "main")
        path = str(source.get("path") or "/")
        enable = getattr(gh, "enable_pages_from_branch", None)
        if not callable(enable):
            raise BootstrapError(
                "устаревший checkout core: scripts/repo_new.py без метода "
                "enable_pages_from_branch — обновите core, иначе Pages листа "
                "не включатся"
            )
        pages = str(enable(full_name, branch, path))
    labels = [
        {
            "name": item["name"],
            "result": gh.ensure_label(
                full_name, item["name"], item["color"], item.get("description", "")
            ),
        }
        for item in plan["labels"]
    ]
    variables = [
        {
            "name": item["name"],
            "result": put_variable_soft(
                gh, full_name, item["name"], item["value"], state
            ),
        }
        for item in plan["variables"]
    ]
    issue_step = next(
        (step for step in plan.get("steps", []) if step.get("id") == "first_issue"),
        {},
    )
    issue = dict(plan.get("first_issue") or {})
    issue_number = 0
    issue_repo = ""
    issue_outcome = "skipped"
    if issue_step or issue:
        for key in ("title", "body", "labels"):
            if key in issue_step:
                issue[key] = issue_step[key]
        issue_repo = str(issue_step.get("repo") or full_name).strip() or full_name
        issue["repo"] = issue_repo
        issue_outcome, issue_payload = rn._reconcile_first_issue(gh, issue)
        issue_number = int(issue_payload.get("number") or 0)
    return {
        "initial_commit": initial_commit,
        "pages": pages,
        "labels": labels,
        "variables": variables,
        "issue": issue_number,
        "issue_outcome": issue_outcome,
        "issue_repo": issue_repo,
    }


def delete_repo(gh: Any, full_name: str) -> None:
    """Удалить репо: DELETE /repos/{full} тем же Administration-токеном.

    Прямой запрос через универсальный request() библиотеки — отдельного
    метода delete_repo в repo_new нет (он не нужен остальным её пользователям).
    """
    gh.request("DELETE", f"/repos/{full_name}")


# --------------------------------------------------------------------- main
def write_result(path: str, payload: dict[str, Any]) -> None:
    """Сохранить JSON-результат для артефакта workflow (bootstrap-result.json).

    Ошибка записи фатальна: потребитель подтверждает bootstrap только по
    артефакту, поэтому молча потерянный файл нельзя считать успехом.
    """
    if not path:
        return
    try:
        Path(path).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        raise BootstrapError(f"не удалось записать {path}: {exc}") from exc


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    state: dict[str, Any] = {}
    try:
        token = os.environ.get("GH_TOKEN", "").strip()
        if not token:
            raise BootstrapError(
                "env GH_TOKEN не задан (в workflow — App-токен шага «Admin App token»)"
            )
        rn = load_repo_module(args.core_scripts)
        gh = rn.GitHub(token=token)
        if args.mode == "test":
            result = run_test(args, gh, rn, state)
        elif args.mode == "delete":
            result = run_delete(args, gh, rn, state)
        else:
            result = run_create(args, gh, rn, state)
    except Exception as exc:  # CLI: любая ошибка — сообщение + exit 1
        if os.environ.get("BOOTSTRAP_DEBUG"):
            traceback.print_exc()
        print(f"repo_bootstrap: ошибка: {exc}", file=sys.stderr)
        payload: dict[str, Any] = {"error": str(exc)}
        # Верхний уровень — контракт producer'а: repo/repo_status читаются
        # без распаковки state. state остаётся для совместимости с прежним
        # контрактом и содержит partial-состояние bootstrap'а.
        for key in ("repo", "repo_status"):
            if state.get(key) is not None:
                payload[key] = state[key]
        if state:
            payload["state"] = state
        try:
            write_result(args.out, payload)
        except BootstrapError as write_exc:
            print(
                f"repo_bootstrap: ошибка записи bootstrap-result: {write_exc}",
                file=sys.stderr,
            )
        return 1
    try:
        write_result(args.out, result)
    except BootstrapError as exc:
        if os.environ.get("BOOTSTRAP_DEBUG"):
            traceback.print_exc()
        print(f"repo_bootstrap: ошибка: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
