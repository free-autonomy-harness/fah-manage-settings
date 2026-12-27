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
| `fah.config.yml` | каноническая identity-карта (owner/repos) + `api_keys`/`model_templates` + `providers`/`models`/`merge.retry` (секретов нет) |
| `scripts/fah_config.py` | канонические имена репо (`REPO_ANCHOR` + `REPO_MAP_SHA256`-пин, `canonical_repo()`, fail-closed) |
| `scripts/harness_config.py` | strict loader + валидатор + CLI `harness.yml` (без сети) |
| `scripts/key_inventory.py` | inventory имён ключей и слотов из окружения + `fah.config.yml` (значения не печатает) |
| `scripts/reconcile.py` | reconcile GitHub Actions Variables из `harness.yml` (plan/apply/verify) + drift-отчёт |
| `bootstrap/app-manifest.yml` | файл-источник прав Admin App `free-autonomy-harness-settings` |
| `bootstrap/manifest_url.py` | одноразовая ссылка создания App по манифесту |
| `scripts/apply.py` | применяет `settings.yml`: защита веток, ветки задач, Pages |
| `scripts/app_permissions.py` | самопроверка фактических прав App по манифесту |
| `scripts/repo_bootstrap.py` | CLI создания/удаления репозиториев (`manage / repo-new`) |
| `scripts/spec_merge.py` | доверенный merge SPEC PR (data-файл) |
| `scripts/harness_edit_merge.py` | доверенный merge meta-edit PR (правка базового харнеса) |
| `scripts/kernel_merge.py` | доверенный merge kernel PR в `fah-core` (meta-review + verify + give-up + post-merge selftest) |
| `scripts/manual_dev_merge.py` | доверенный merge по frozen manual-channel policy |
| `scripts/channel_gen.py` | `scan`/`check`/`add`/`self`/`cleanup` manual-dev каналов (dry-run default, `--write`) |
| `scripts/merge_train.py` | автономный merge-train: оценка enabled-каналов и dispatch `manual-dev-merge` по lane |
| `scripts/auto_channel.py` | proposals merge-train → policy-PR (`extract`/`apply`/`apply-all`/`lifecycle`) |
| `scripts/channel_cleanup.py` | disable мёртвых каналов → policy-PR (CLI `run [--dry-run] [--json]`, запись по умолчанию) |
| `scripts/config_sync.py` | разнос shared-блока `fah.config.yml` (identity + `api_keys`/`model_templates`, `_SHARED_SECTIONS`) в остальные репо (`check-all`/`apply-all`) |
| `scripts/decision_model.py` | decision-слой Snap (Nemotron, NVIDIA chat-completions) |
| `scripts/snap_priority.py` | Snap-приоритизация готовых каналов merge-train (fallback `channel_id`) |
| `scripts/review_stream_dispatch.py` | выбор свободного потока ревью для `meta-review` по lease-ам `fah-verify` |
| `manual-dev-channels.yml` | frozen policy manual-dev каналов (live main 28.12.2026: 911 записей — 378 enabled / 533 disabled audit-записей; растёт автоматически) |
| `scripts/gh.py` | минимальный REST-клиент GitHub (только stdlib) |
| `.github/workflows/manage.yml` | `manage / settings`: cron `*/30 * * * *` + `workflow_dispatch` с input `command` (default `verify`) |
| `.github/workflows/app-permissions.yml` | `manage / app-permissions`: cron `17 5 * * *` + ручной |
| `.github/workflows/repo-new.yml` | `manage / repo-new`: только `workflow_dispatch` |
| `.github/workflows/spec-merge.yml` | `manage / spec-merge`: только `workflow_dispatch` |
| `.github/workflows/harness-edit-merge.yml` | `manage / harness-edit-merge`: только `workflow_dispatch` |
| `.github/workflows/kernel-merge.yml` | `manage / kernel-merge`: `repository_dispatch` (`kernel-merge`) или `workflow_dispatch` |
| `.github/workflows/manual-dev-merge.yml` | `manage / manual-dev-merge`: `workflow_dispatch` (+ dispatch от merge-train), frozen channel + exact SHA + lane |
| `.github/workflows/merge-train.yml` | `manage / merge-train`: `workflow_run` (`manual-dev-merge`, `ci`) + `producer-complete` + cron `*/15 * * * *` |
| `.github/workflows/auto-channel.yml` | `manage / auto-channel`: `workflow_run` после `merge-train` — lifecycle + apply proposals |
| `.github/workflows/channel-cleanup.yml` | `manage / channel-cleanup`: cron `43 3 * * *` + `workflow_dispatch` (`dry_run` default true) |
| `.github/workflows/config-sync.yml` | `manage / config-sync`: push по `fah.config.yml` + `workflow_dispatch` (`dry_run` default true) — PR `config-sync/<source-sha-12>` |
| `.github/workflows/ci.yml` | `ci`: push в `main` + `pull_request` — gitleaks, unit tests, `channel-policy` offline strict |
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
  нативный `test` = success, без immune-путей, give-up/cancelled, kill switches
  выключены. Actor-гейт: автоматический `repository_dispatch` — только от бота
  `free-autonomy-harness-bot`; ручной запуск — только от `HARNESS_OPERATOR`.
  После merge — post-merge selftest на merge-коммите (failure → pause +
  auto-revert; timeout/недоступность → pause + fail-closed exit 4).
- `manage / manual-dev-merge` — сливает замороженные manual-dev каналы по
  `manual-dev-channels.yml` (`channel_id` + `expected_head_sha` + `lane` +
  optional `policy_ref`): fresh `meta-review` на exact SHA, native checks,
  exact path-set, `HARNESS_PAUSED` известен (manage + target), pause/TOCTOU
  перепроверка перед merge. Не `FORCE_MERGE`, без rebase и label mutation.
  Actor: `HARNESS_OPERATOR` или bot `free-autonomy-harness-settings[bot]`
  (merge-train).
- `manage / merge-train` → `manage / auto-channel` → `manage / channel-cleanup`
  — автоматика вокруг каналов: train только dispatch'ит `manual-dev-merge` в
  свободные lane (читает `manual-dev-channels.yml`, готовые каналы; порядок —
  Snap `snap_priority.py`, fallback `channel_id`; при
  `HARNESS_AUTO_CHANNELS=1` кладёт proposal'ы в `merge-train-plan.json`);
  auto-channel применяет proposals и lifecycle открытых `auto/channel/*` PR;
  channel-cleanup (cron `43 3 * * *`) выключает enabled-каналы на
  merged/closed PR. Ни один сам не мержит: все правки policy идут PR'ом
  через штатный гейт (meta-review + trusted merger по exact SHA).
- `manage / config-sync` — push по `fah.config.yml` разносит shared-блок
  identity-карты (owner/repos/repo_aliases + `REPO_MAP_SHA256`) и shared-секции
  `api_keys`/`model_templates` (`_SHARED_SECTIONS`) в core, work, verify,
  shell, console, connection, docs PR'ом `config-sync/<source-sha-12>`; сам не
  мержит. `HARNESS_PAUSED=true` → no-op.
- `channel_gen.py check --offline --strict` — CI-гейт `channel-policy` для PR,
  меняющих `manual-dev-channels.yml` или `tests/test_manual_dev_merge.py`:
  frozen-набор и enabled-множество (= ровно текущая открытая волна) должны
  совпасть; старые литералы (`harness-*`) допустимы только в disabled
  audit-записях: 11 со старым `repository` (`harness-core`/`harness-work`),
  11 с channel_id `harness-*` (набор другой), объединение — 18 уникальных из
  533 disabled.

`manual-dev-channels.yml` — policy-файл: правится только policy-PR'ами
(self-канал `fah-manage-settings-<N>`, ровно `manual-dev-channels.yml` +
`tests/test_manual_dev_merge.py`) и автоматикой; руками его не редактируют.
Live-состояние на 28.12.2026: 911 записей (378
`enabled: true`, 533 `enabled: false` audit-записи); все enabled — на
канонических репо `fah-*` (больше всего self-каналов
`fah-manage-settings`, затем `fah-work`, `fah-core`, `fah-shell`). Набор
меняется автоматически (auto-channel/cleanup), конкретные числа — снимок.

## Imмунитет

Пути `manage-settings/` и `verify/` — агент (`work / agent`) не может трогать.
Мутационные проверки подтверждают, что агент не получает доступа к
`fah-verify`/`fah-manage-settings`.

## Устаревшее (не использовать)

- Старые имена `harness-core` / `harness-work` / `harness-console` заменены на
  `fah-core` / `fah-work` / `fah-console` (CV156); в живых конфигах, коде и
  документах их быть не должно. Исключение — disabled audit-записи в
  `manual-dev-channels.yml` (`enabled: false`, исторические литералы, не
  переписываются): 11 со старым `repository` (`harness-core`/`harness-work`),
  11 с channel_id `harness-*` (другой набор), объединение — 18 уникальных;
  enabled-записей со старыми именами нет.
- sandbox/lab удалены 2026-12-09 (манифесты архивные, `enabled: false`).
- Gemini заменён на одну `NVIDIA_API_KEY` (CV148).
- Ручной merge не norma: авто-merge контуром AI-review + trusted merger.

## Команды тестов (manage-settings)

```bash
python3 -m py_compile scripts/*.py bootstrap/manifest_url.py
python3 -m unittest discover -s tests
python3 scripts/channel_gen.py check --offline --strict
python3 scripts/harness_config.py harness.yml --owner free-autonomy-harness
```
