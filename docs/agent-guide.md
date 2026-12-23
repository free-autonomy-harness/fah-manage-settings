# Справочник агента: fah-manage-settings

Компактный рабочий справочник для агента/субагента, работающего с настройками
GitHub `fah-manage-settings` (декларативная настройка организации:
защита веток, Pages, создание репозиториев, самопроверка прав Admin App).
Это **не writer кода** — только настройки GitHub через API.

## Где что лежит

| Путь | Назначение |
|---|---|
| `settings.yml` | источник истины для `manage / settings`: защита веток, discovery, targets, Pages |
| `harness.yml` | декларативный конфиг Variables инфра-репо (единственный владелец variables-слоя) |
| `harness.lock.yml` | managed index Variables (per-copy repo/hash): авторизует `repo -> repo` и absent-удаление; value-free, пишет только PR-цикл |
| `scripts/harness_config.py` | strict loader + валидатор + CLI `harness.yml` (без сети) |
| `scripts/reconcile.py` | reconcile GitHub Actions Variables из `harness.yml` (plan/apply/verify) + drift-отчёт |
| `bootstrap/app-manifest.yml` | файл-источник прав Admin App `free-autonomy-harness-settings` |
| `bootstrap/manifest_url.py` | одноразовая ссылка создания App по манифесту |
| `scripts/apply.py` | применяет `settings.yml`: защита веток, ветки задач, Pages |
| `scripts/app_permissions.py` | самопроверка фактических прав App по манифесту |
| `scripts/repo_bootstrap.py` | CLI создания/удаления репозиториев (`manage / repo-new`) |
| `scripts/spec_merge.py` | доверенный merge SPEC PR (data-файл) |
| `scripts/harness_edit_merge.py` | доверенный merge meta-edit PR (правка базового харнеса) |
| `scripts/gh.py` | минимальный REST-клиент GitHub (только stdlib) |
| `.github/workflows/manage.yml` | `manage / settings`: cron `*/30 * * * *` + `workflow_dispatch` с input `command` (default `verify`) |
| `.github/workflows/app-permissions.yml` | `manage / app-permissions`: cron `17 5 * * *` + ручной |
| `.github/workflows/repo-new.yml` | `manage / repo-new`: только `workflow_dispatch` |
| `.github/workflows/spec-merge.yml` | `manage / spec-merge`: только `workflow_dispatch` |
| `.github/workflows/harness-edit-merge.yml` | `manage / harness-edit-merge`: только `workflow_dispatch` |
| `tests/` | юнит-тесты без сети |

## Роли

- `work` — единственный, кто пишет код (модель в контейнере, патч артефактом).
- `core` — выбирает задачу, запускает `work`, проверяет патч, создаёт и мержит PR.
- `manage-settings` — меняет только настройки GitHub через API. Код не пишет.

## Что делает `manage / settings`

1. Применяет branch protection из `settings.yml` (идемпотентно). Для репо из
   `repositories` сбой чтения/записи защиты fail-closed: сообщение
   `<repo>: HTTP <code>` и non-zero exit. Мягкий skip (`protection skipped`) —
   только для репо вне явного списка (discovery/исключённые).
2. Для каждой открытой `harness:task` создаёт в целевом репо ветку
   `harness/issue-<номер>` от default branch, если её нет.
3. Для закрытых задач с `harness:done` удаляет такую ветку.
4. При отсутствии открытых задач — `no harness:task issues; nothing to do`, exit 0.
5. Синхронизирует Pages `build_type: workflow` для репозиториев с `pages.enabled`.
6. После существующих шагов, только при `workflow_dispatch` с `main`, сверяет
   GitHub Actions Variables из `harness.yml` (`scripts/reconcile.py`) отдельным
   токен-шагом `reconcile-token` (`continue-on-error`; ровно
   `variables: write`, `issues: write` — пустой токен ловится guard'ом
   reconcile-шага, `exit 1` без fallback) и reconcile-шагом без
   `continue-on-error` (финальный `exec`, exit блокирующий; отчёт — в
   audit-issue из `AUDIT_ISSUE`, default `free-autonomy-harness/fah-core#15`).

Запуск: `workflow_dispatch` с input `command` (`verify` — default, `plan` —
предпросмотр, `apply` — только при `workflow_dispatch` на `refs/heads/main`;
значение идёт только через env `MODE`, apply-guard по `GITHUB_EVENT_NAME`) или
по cron каждые 30 минут. Cron неизменен (`*/30 * * * *`), но reconcile-шаги
dispatch-only (`if:` обоих шагов), поэтому schedule до enablement reconcile
не запускает; после снятия обеих `if:` schedule получит shell-default
`MODE=verify`. Перед применением прогоняются юнит-тесты.

## Managed index `harness.lock.yml`

`harness.lock.yml` рядом с `harness.yml` фиксирует, какими копиями Variables
владеет харнес: `copies: {repo: sha256(value)[:16]}` на каждую копию
(org-копия — зарезервированный ключ `$org`). Reconcile читает lock **только
из checkout** (запись через Contents API и `contents: write` для этого
запрещены), сверяет `harness_schema` с `version` из `harness.yml` до любых
API-вызовов (mismatch = `CONFIG`, exit 1 во всех режимах) и только по lock
делает `repo -> repo` переход и absent-удаление копий вне declared repos
(hash копии сверяется с lock, перед DELETE — CAS GET, после DELETE —
read-back: 404 успех, 200 = BLOCKED без повторного DELETE). Без lock копия
вне scope = `UNMANAGED`; stale-записи lock (имя не в конфиге, scope
mismatch) = явный `INFO` без удаления.

Перегенерация — обычным PR-циклом, атомарно и только в файл с basename
`harness.lock.yml`:

```bash
python3 scripts/reconcile.py --config harness.yml --owner <owner> \
  --write-lock harness.lock.yml          # merge: pending sources сохраняются
python3 scripts/reconcile.py --config harness.yml --owner <owner> \
  --write-lock harness.lock.yml --prune  # удалить больше не объявленное
```

`--write-lock` — отдельное действие (не с `--plan/--apply/--verify/
--report-to`) и не ходит в GitHub; `--lock PATH` для него необязателен.

## Права App — один файл

`bootstrap/app-manifest.yml` — файл-источник прав Admin App. Ожидаемые права:
`administration`, `contents`, `issues`, `pull_requests`, `actions`, `pages`,
`variables` — `write`; `checks`, `statuses` — `read`; `metadata` —
`read`. Права проверяются через `GET /app/installations` и практические пробы
(`app_permissions.py`). Права App меняются только в UI GitHub.
`pull_requests: write` и `checks` подтверждены живыми прогонами (run
47627002710 и merge run 48067435843): `Checks: write` нужен App ревьюера,
который создаёт check run `meta-review`, Admin App его только читает.
`statuses: read` нужен merger'ам — они читают commit statuses
`harness/verify`/`external/verify`; rebase (`update-branch`) дополнительно
требует `contents: write`.

## Доверенные merge

- `manage / spec-merge` — сливает только PR, меняющие ровно один data-файл
  `SPEC.md` (перепроверка после rebase). Konflikты — один rebase-retry.
- `manage / harness-edit-merge` — сливает PR мета-редактора в `fah-work` только
  при kill switch off + label `harness:meta-edit` + ровно один файл allow-list
  + `meta-review` = success на том же head SHA. Kill switch
  `HARNESS_META_EDIT_PAUSE=true` (в `manage-settings` или целевом репо) —
  fail-closed.
- `manage / kernel-merge` — сливает kernel PR в `fah-core` при ВСЕХ гейтах:
  `meta-review` = success, `harness/verify` + `external/verify` +
  нативный `test` = success, без immune-путей, kill switches выключены.
  Actor-гейт: автоматический `repository_dispatch` — только от бота
  `free-autonomy-harness-bot`; ручной запуск — только от `HARNESS_OPERATOR`.

## Imмунитет

Пути `manage-settings/` и `verify/` — агент (`work / agent`) не может трогать.
Мутационные проверки подтверждают, что агент не получает доступа к
`fah-verify`/`fah-manage-settings`.

## Устаревшее (не использовать)

- Старые имена `harness-core` / `harness-work` / `harness-console` заменены на
  `fah-core` / `fah-work` / `fah-console` (CV156); в живых конфигах, коде и
  документах их быть не должно.
- sandbox/lab удалены 2026-12-09 (манифесты архивные, `enabled: false`).
- Gemini заменён на одну `NVIDIA_API_KEY` (CV148).
- Ручной merge не norma: авто-merge контуром AI-review + trusted merger.

## Команды тестов (manage-settings)

```bash
python3 -m py_compile scripts/gh.py scripts/apply.py scripts/app_permissions.py scripts/repo_bootstrap.py scripts/spec_merge.py scripts/harness_edit_merge.py bootstrap/manifest_url.py
python3 -m unittest discover -s tests
python3 scripts/harness_config.py harness.yml --owner free-autonomy-harness
```
