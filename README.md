# manage-settings

Это **не** writer кода. Это declarative-настройка GitHub для организации
`free-autonomy-harness`: защита веток, рабочие ветки по задачам, GitHub Pages,
создание репозиториев под задачи и самопроверка прав Admin App. Каталог
служебных лейблов живёт в `core` (`bootstrap_labels.py`, `dispatch.py`); этот
репозиторий применяет его только к репозиториям, которые создаёт сам через
`manage / repo-new`.

Роли:

- `work` — единственный, кто пишет код (модель в контейнере, патч артефактом).
- `core` — выбирает задачу, запускает `work`, проверяет патч, создаёт и мержит PR. Код не пишет.
- `manage-settings` (здесь) — меняет только настройки GitHub через API. Код не пишет.

## Что здесь лежит

| Путь | Назначение |
|---|---|
| `settings.yml` | источник истины для `manage / settings`: защита веток, discovery, targets, Pages |
| `harness.yml` | декларативный конфиг GitHub Actions Variables инфра-репо (единственный владелец variables-слоя) |
| `harness.lock.yml` | managed index Variables (scope + per-copy repo/hash): авторизует `repo -> repo` и absent-удаление, value-free; пишет только PR-цикл |
| `fah.config.yml` | каноническая identity-карта (owner/repos) + `api_keys`/`model_templates` + `providers`/`models`/`merge.retry` (значений секретов нет) |
| `scripts/fah_config.py` | канонические имена репозиториев из `fah.config.yml` (`REPO_ANCHOR` + `REPO_MAP_SHA256`-пин, fail-closed `canonical_repo()`) |
| `scripts/harness_config.py` | строгий YAML-loader + валидатор + CLI для `harness.yml` (без сети) |
| `scripts/key_inventory.py` | динамический inventory имён ключей и числа слотов из окружения + `fah.config.yml` (значения не печатает) |
| `scripts/reconcile.py` | reconcile GitHub Actions Variables из `harness.yml` (plan/apply/verify) + drift-отчёт одним комментарием |
| `bootstrap/app-manifest.yml` | **единственный файл-источник прав** Admin App `free-autonomy-harness-settings` |
| `bootstrap/manifest_url.py` | печатает одноразовую ссылку создания App по манифесту |
| `scripts/apply.py` | применяет `settings.yml`: защита веток, ветки задач, Pages |
| `scripts/app_permissions.py` | самопроверка фактических прав App по манифесту и публикация отчёта |
| `scripts/repo_bootstrap.py` | CLI создания и удаления репозиториев (`manage / repo-new`) |
| `scripts/spec_merge.py` | доверенный merge SPEC PR (data-файл) |
| `scripts/harness_edit_merge.py` | доверенный merge meta-edit PR (правка базового харнеса, P-H2.7c) |
| `scripts/kernel_merge.py` | доверенный merge kernel PR в `fah-core` (meta-review + verify statuses + post-merge selftest/auto-revert) |
| `scripts/manual_dev_merge.py` | доверенный merge по frozen manual-channel policy |
| `scripts/channel_gen.py` | аудит/проверка/генерация manual-dev каналов: `scan`/`check`/`add`/`self`/`cleanup` (по умолчанию dry-run, `--write` применяет) |
| `scripts/merge_train.py` | автономный merge-train: выбирает готовые enabled-каналы и dispatch'ит `manage / manual-dev-merge` по lane (сам не мержит) |
| `scripts/auto_channel.py` | исполняющая часть `manage / auto-channel`: proposals merge-train → policy-PR (`extract`/`apply`/`apply-all`/`lifecycle`) |
| `scripts/channel_cleanup.py` | исполняющая часть `manage / channel-cleanup`: disable enabled-каналов на merged/closed PR → policy-PR (CLI `run [--dry-run] [--json]`, запись по умолчанию) |
| `scripts/config_sync.py` | разнос shared-блока `fah.config.yml` (owner/repos/repo_aliases + `REPO_MAP_SHA256`-пин + shared-секции `api_keys`/`model_templates`, `_SHARED_SECTIONS`) в остальные репо (`check-all`/`apply-all`) |
| `scripts/decision_model.py` | decision-слой Snap (Nemotron): типизированные `noul`/`choice`/`score` через NVIDIA chat-completions |
| `scripts/snap_priority.py` | Snap-приоритизация готовых каналов merge-train (fallback — детерминированный порядок `channel_id`) |
| `scripts/review_stream_dispatch.py` | выбор свободного потока ревью для dispatch `meta-review` по lease-ам в `fah-verify` |
| `manual-dev-channels.yml` | frozen repository/base/head/PR/native/path/issue policy manual-dev каналов (live-манифест и audit-записи) |
| `scripts/gh.py` | минимальный REST-клиент GitHub, только stdlib |
| `.github/workflows/manage.yml` | `manage / settings`: cron `*/30 * * * *` и `workflow_dispatch` с input `command` (default `verify`) |
| `.github/workflows/app-permissions.yml` | `manage / app-permissions`: cron `17 5 * * *` (ежедневно) и `workflow_dispatch` |
| `.github/workflows/repo-new.yml` | `manage / repo-new`: только `workflow_dispatch` |
| `.github/workflows/spec-merge.yml` | `manage / spec-merge`: только `workflow_dispatch` |
| `.github/workflows/harness-edit-merge.yml` | `manage / harness-edit-merge`: только `workflow_dispatch` |
| `.github/workflows/kernel-merge.yml` | `manage / kernel-merge`: `repository_dispatch` (`kernel-merge` от `core/publish`) или `workflow_dispatch` |
| `.github/workflows/manual-dev-merge.yml` | `manage / manual-dev-merge`: только `workflow_dispatch` + dispatch от merge-train, frozen channel + exact SHA + lane |
| `.github/workflows/merge-train.yml` | `manage / merge-train`: `workflow_run` (`manual-dev-merge`, `ci`), `repository_dispatch` (`producer-complete`), cron `*/15 * * * *` и `workflow_dispatch` (`dry_run` default true) |
| `.github/workflows/auto-channel.yml` | `manage / auto-channel`: `workflow_run` после `merge-train` — lifecycle открытых auto-PR + apply proposals (policy-PR) при `HARNESS_AUTO_CHANNELS=1` |
| `.github/workflows/channel-cleanup.yml` | `manage / channel-cleanup`: cron `43 3 * * *` + `workflow_dispatch` (`dry_run` default true) — policy-PR на disable мёртвых каналов |
| `.github/workflows/config-sync.yml` | `manage / config-sync`: push в `main` по `fah.config.yml` + `workflow_dispatch` (`dry_run` default true) — PR в target-репо (ветка `config-sync/<source-sha-12>`) |
| `.github/workflows/ci.yml` | `ci`: push в `main` + `pull_request` — gitleaks (added lines), unit tests, offline strict gate `channel-policy` для PR с policy-файлами |
| `docs/agent-guide.md` | компактный справочник агента по этому репозиторию |
| `tests/` | юнит-тесты без сети |

## Желаемое состояние

`settings.yml` — источник истины для применятеля настроек. Там перечислены:

- `discover_repositories` / `exclude_repositories` / `exclude_prefixes` /
  `default_protection` — новые репозитории организации подхватываются
  автоматически (раз в 30 минут по cron) и получают защиту default branch;
  имена с префиксом `harness-test-` не попадают под `default_protection`
  (это временные смоук-репозитории `repo-new`);
- `repositories` — репозитории с индивидуальными правилами защиты их `main`
  (contexts, PR, force push, deletions); у записи может быть блок `pages`
  с `build_type` для GitHub Pages;
- `targets` — соответствие `target:<alias>` / `[alias]` из issue и реального репозитория;
- `task_repo` / `task_label` — где искать задачи (`fah-core`, `harness:task`).

## Декларативный `harness.yml`

`harness.yml` в корне — единственный источник истины для GitHub Actions
Variables инфра-репо харнеса (спека `HARNESS_YML.md` v1.1). Это инертные
данные: значения не подставляются в workflow как `${{ ... }}`, не логируются
и никогда не содержат секретов — только имена в `impure`.

Схема v1: `version: "1"`, опциональный `owner` (иначе runtime owner App'а),
`repos` (alias → bare name + `kind`), `variables` (NAME → `value` XOR
`state: absent`, `scope: repo|org`, `repos`, для org — `visibility` и
`selected_repos`) и `impure` (имена секретов/runtime-переменных и ручные
действия). Placeholders только `{owner}` и `{repos.<alias>}`; owner
литералом в значении запрещён. Runtime-переменные (`HARNESS_PAUSED`,
`HARNESS_DRY_RUN`, `HARNESS_TARGET*`, …) и `GITHUB_*` в файл не входят.

`scripts/harness_config.py`:

- strict loader — ровно один YAML-документ, top-level map, все скаляры
  строками (без YAML 1.1 коэрции `on`/`yes`/`01`/дат), без
  anchors/aliases/merge/явных тегов/duplicate keys/multiline; лимиты
  256 KiB, глубина 4, 10 000 узлов, BOM и невалидный UTF-8 отвергаются;
- валидатор — имена `^[A-Z][A-Z0-9_]*$`, casefold-уникальность,
  secret-like правила (`HARNESS_KEY_SLOTS` разрешён), runtime denylist,
  значение ≤ 48 KiB одной printable-строкой, secret-scan;
- cross-check — `settings.yml` (owner/task_repo/targets/repositories),
  `bootstrap/app-manifest.yml` (owner) и опционально `targets/*.yml`
  локального core (`--core-dir`); без core targets — явный `SKIP`.

```bash
python3 scripts/harness_config.py harness.yml --owner free-autonomy-harness
python3 scripts/harness_config.py harness.yml --owner acme --json   # форк
python3 scripts/harness_config.py harness.yml --owner free-autonomy-harness \
  --settings settings.yml --app-manifest bootstrap/app-manifest.yml \
  --core-dir ../fah-core
```

Exit 0 — валидно, 1 — CONFIG. `--strict` делает SKIP cross-check'а ошибкой.
Ошибки печатают YAML-путь и правило, но никогда значение переменной.

### Managed index `harness.lock.yml`

`harness.lock.yml` в корне — индекс управляемых Variables: какие копии
харнес реально считает своими. Он нужен для перехода `repo -> repo`
(HARNESS_YML §7.6, открытый вопрос §11 Q2): без индекса копия переменной в
другом репо неотличима от unmanaged и никогда не удаляется.

Формат (value-free; значений и секретов нет, только hash на каждую копию):

```yaml
lock_version: "1"
harness_schema: "1"        # версия схемы harness.yml, под которую снят lock
variables:
  HARNESS_VERIFY_REPO:
    scope: repo
    copies:                  # per-copy: bare-имя репо -> sha256(value)[:16]
      fah-core: "ec288756842395b6"
      fah-work: "ec288756842395b6"
  ORG_X:
    scope: org
    copies:
      $org: "0123456789abcdef"  # зарезервированный ключ единственной org-копии
```

- Lock читается **только из checkout**: рядом с `--config` или `--lock PATH`.
  Никаких записей lock через Contents API нет (и `contents: write` для этого
  не нужен): файл пишет человек/агент обычным PR-циклом.
- `harness_schema` сверяется с `version` из `harness.yml` **до любых
  API-вызовов**. Mismatch = `CONFIG`, exit 1 в любом режиме (включая
  `plan` и `--write-lock`); это не `BLOCKED` и не тихий игнор.

Семантика reconcile:

- нет файла — нет индекса, поведение прежнее: копии вне объявленного
  scope = `UNMANAGED` (reason содержит `§11 Q2`), ничего не удаляется;
- с lock: если переменная объявлена в repo B, а lock помнит её в repo A
  (A больше не объявлен), reconcile сначала создаёт/обновляет все копии в
  B и проверяет их read-back, и только потом CAS-удаляет копию в A
  (повторный GET перед DELETE);
- `state: absent` работает и с lock: копии вне declared repos удаляются
  только при совпадении hash копии с lock (CAS), при расхождении —
  `BLOCKED` без удаления;
- lock расходится (hash копии A не совпал с lock) → `BLOCKED`, источник не
  удаляется; повторный `apply` на неизменном состоянии = 0 записей;
- stale-записи lock (имя больше не в `harness.yml`, scope mismatch)
  показываются явным `INFO` в drift-отчёте и никогда не удаляются молча;
- после каждого DELETE выполняется read-back: GET 404 = успех, GET 200 =
  `BLOCKED` без повторного DELETE, ошибка чтения = `BLOCKED`;
- переходы `repo <-> org` lock не авторизует — они идут по матрице §7.6.

Перегенерация (merge, без GitHub-вызовов):

```bash
python3 scripts/reconcile.py --config harness.yml --owner <owner> \
  --write-lock harness.lock.yml
# удалить записи, которых больше нет в harness.yml / вне declared repos:
python3 scripts/reconcile.py --config harness.yml --owner <owner> \
  --write-lock harness.lock.yml --prune
```

`--write-lock` — отдельное действие (не с `--plan/--apply/--verify/
--report-to`), пишет только файл с basename `harness.lock.yml` атомарно
(temp + `os.replace`). Без `--prune` он **мержит**: declared-копии
обновляются, extra/pending источники (старый репо во время перехода)
сохраняются. `--lock PATH` для `--write-lock` необязателен: по умолчанию
базой служит сам записываемый файл (или lock рядом с конфигом). Перегенерировать
нужно **после** apply изменения `harness.yml` на main: во время перехода lock
обязан ещё указывать старый репо, иначе источник не будет удалён. В форке
значения резолвятся от owner форка, поэтому lock там перегенерируется.

Inventory имён ключей и число слотов считает `scripts/key_inventory.py`:
он перечисляет фактически настроенные имена
(`NVIDIA_API_KEY` + `_1.._16`, `SUBQ_API_KEY` + `_2.._16`) и суммирует
декларативные `providers.<name>.limit` из `fah.config.yml`. Значения ключей
не читаются в вывод и не печатаются. Это отчётный инструмент: в GitHub
variables он ничего не публикует, поэтому `HARNESS_KEY_SLOTS` остаётся
управляемой переменной в `harness.yml` (её читает dispatch в fah-core),
пока fah-core#329 не переведёт dispatch на динамический inventory. Пустой
набор ключей сохраняет прежний коридор `HARNESS_KEY_SLOTS` (иначе 1).

```bash
python3 scripts/key_inventory.py          # имена ключей и слоты
python3 scripts/key_inventory.py --json   # value-free JSON
```

## Что делает `manage / settings`

1. Применяет branch protection из `settings.yml` (идемпотентно: если совпадает — ничего не меняет).
   Для репозитория из `repositories` сбой применения защиты **fail-closed**:
   403/401 при чтении или ошибка записи → `error: branch protection failed:
   <repo>: HTTP <code>` и non-zero exit (токен не печатается). Мягкий skip
   (`protection skipped`) остаётся только для репозиториев вне явного списка
   (discovery/исключённых): приватный репозиторий бесплатной организации без
   branch protection не должен ронять весь cron. При сбое защита никогда не
   удаляется и не ослабляется.
2. Для каждой открытой `harness:task` создаёт в целевом репо рабочую ветку
   `harness/issue-<номер>` от текущей default branch, если её ещё нет.
3. Для закрытых задач с `harness:done` удаляет такую ветку.
4. Если открытых задач нет — пишет `no harness:task issues; nothing to do` и завершается с кодом 0.
5. Для репозиториев с `pages.enabled: true` синхронизирует Pages
   `build_type: workflow`: legacy-сборка публикует исходники, а не собранный
   bundle. Этот шаг запускается отдельным Pages-токеном (`--only-pages`), если
   такой токен удалось получить.
6. После существующих шагов, только при ручном запуске с `main`, сверяет
   GitHub Actions Variables из `harness.yml` (`scripts/reconcile.py`):
   отдельный токен-шаг `reconcile-token` (`continue-on-error`, права ровно
   `variables: write`, `issues: write`) минтит токен для reconcile-шага;
   пустой токен —
   `exit 1` без fallback на основной токен. Drift-отчёт одним комментарием
   публикуется в audit-issue из env `AUDIT_ISSUE` (переменная
   `HARNESS_AUDIT_ISSUE`, по умолчанию `free-autonomy-harness/fah-core#15`,
   формат `owner/repo#N`); exit reconcile-шага — финальный exit reconcile
   (drift всегда блокирующий, `--mode report` нет).

Запуск: вручную `workflow_dispatch` с input `command` (`verify` — default,
read-only drift-check; `plan` — предпросмотр без записей; `apply` — записи,
допустим только при `workflow_dispatch` на `refs/heads/main`) или по
расписанию каждые 30 минут. Reconcile-шаги на этой стадии dispatch-only
(`if:` обоих шагов — токен и reconcile), поэтому schedule reconcile не
запускает; cron неизменен (`*/30 * * * *`). После enablement (снятия обеих
`if:`-строк) schedule получит пустой input и shell-default `MODE=verify` —
этот default load-bearing и удерживает cron от `apply`.
Перед применением настроек workflow прогоняет юнит-тесты.

## Права App — один файл

`bootstrap/app-manifest.yml` — файл-источник прав Admin App
`free-autonomy-harness-settings`. Он же используется для разового создания App
и для регулярной самопроверки.

| Секция | Смысл |
|---|---|
| `default_permissions` | ожидаемые права, выданные App: `administration`, `contents`, `issues`, `pull_requests`, `actions`, `pages`, `variables`, `workflows` — `write`, `checks`, `statuses` — `read`, `metadata` — `read`. Право `variables` выдано 2026-12-04 и подтверждено фактом (живой смоук поставил `HARNESS_TARGET`, проба `GET /repos/{repo}/actions/variables` отвечает 200). Нюанс: в карте прав установки (`GET /app/installations`) ключа `variables` нет — GitHub не отдаёт его там, поэтому проверка подтверждает его практической пробой. `pull_requests: write` подтверждено живым прогоном (run 47627002710), `checks` — живым merge мета-правки (run 48067435843): App читает check-runs. `Checks: write` нужен App ревьюера, который создаёт check run `meta-review` (run 47694129282 показал, что с одним `Checks: read` токен ревьюера не выдавался), Admin App его только читает. `statuses: read` нужен merger'ам: `kernel_merge.py` читает commit statuses `harness/verify`/`external/verify` |
| `required_permissions` | обязательные права и уровень: `administration`, `contents`, `issues`, `variables`, `pull_requests` — `write`, `checks`, `statuses` — `read`. Проверка сравнивает факт с этим списком и при нехватке завершается с кодом 1 (fail-closed). Если факт ниже манифеста, `manage / app-permissions` честно падает — это сигнал выдать право в UI, а не сбой харнеса |
| `permission_usage` | где нужно каждое право — по 403 сразу понятно, что чинить |
| `installation` | `owner: free-autonomy-harness`, `repository_access: all` — иначе новые репозитории не подхватятся |
| `default_events` | пустой список: события App не используются |

Сами права App меняются **только руками в UI GitHub** (Organization → Settings →
GitHub Apps → `free-autonomy-harness-settings` → Permissions). Но владельца не
нужно дёргать за каждым новым permission: harness сам снимает факт через API,
сравнивает его с манифестом и публикует отчёт.

### Самопроверка: `manage / app-permissions`

Workflow `.github/workflows/app-permissions.yml` запускается ежедневно по cron
`17 5 * * *` и вручную. Он вызывает `scripts/app_permissions.py`, который:

- получает карту прав установки через JWT App: `GET
  /app/installations?per_page=100`, находит установку организации и читает её
  `permissions`; покрытие репозиториев проверяется через
  `GET /installation/repositories?per_page=1`;
- независимо делает практические пробы на `free-autonomy-harness/fain`:
  `GET /repos/{repo}`, `GET /repos/{repo}/issues?per_page=1` и
  `GET /repos/{repo}/actions/variables`;
- если JWT-источник недоступен (например, не заданы `MANAGE_APP_ID` или
  `MANAGE_APP_PRIVATE_KEY`), строит вывод по пробам; неизвестный уровень права
  не принимается за его отсутствие. Успешная проба `variables` (200) снимает
  missing, а 401/403 на ней — прямой сигнал, что репозиторное право Variables
  не выдано;
- сравнивает уровни `none < read < write < admin` с `required_permissions`;
- пишет JSON в `app-permissions.json` (артефакт `app-permissions`) и добавляет
  его в step summary; markdown печатает в stdout и публикует в issue-дневник
  `free-autonomy-harness/fah-core#15`;
- дедуплицирует комментарии дневника маркером
  `<!-- app-permissions:sha=<хэш> -->`: новый комментарий появляется только при
  изменении отчёта;
- возвращает 1 при нехватке обязательных прав (fail-closed). В workflow передан
  `--report`, чтобы опубликовать разрыв и не ронять job; шаг также помечен
  `continue-on-error`.

Локальный запуск (нужен installation-токен в `GH_TOKEN`; для JWT-источника —
переменные App):

```bash
GH_TOKEN=<installation-token> \
MANAGE_APP_ID=<app-id> MANAGE_APP_PRIVATE_KEY=<pem> \
python3 scripts/app_permissions.py \
  --manifest bootstrap/app-manifest.yml \
  --repo free-autonomy-harness/fain \
  --out app-permissions.json
```

Без `--report` нехватка прав даст exit 1; `--post-to owner/repo#number`
публикует отчёт в issue.

## Токен App без `permission-*`

В `repo-new.yml`, `app-permissions.yml`, `spec-merge.yml`,
`harness-edit-merge.yml`, `kernel-merge.yml` и `manual-dev-merge.yml` у шага
`actions/create-github-app-token@v2` намеренно **не** перечислены инпуты
`permission-*`: заданы только `app-id`, `private-key` и `owner` (и
`repositories`, где токен надо сузить). Токен получает все права, реально
выданные установке App, поэтому новое право, выданное в UI, подхватывается
сразу — без правки workflow. Явный список сужал бы токен и ломал шаги:
`create-github-app-token` падает целиком, если у установки нет запрошенного
права.

`owner` без `repositories` означает токен на все репозитории установки, а не
только на `manage-settings` (так в `repo-new`, `app-permissions`,
`spec-merge` и `config-sync`). Где scope надо сузить, `repositories` задан:
`kernel-merge.yml` — `fah-core,fah-verify`, `harness-edit-merge.yml` —
`fah-work`, `manual-dev-merge.yml` и `merge-train.yml` — репозитории каналов
(`fah-core`, `fah-work`, `fah-console`, `fah-connection`, `fah-shell`,
`fah-docs`, `fah-verify`, `dev-oauth`, `fah-manage-settings`, `fah-proxy`),
`auto-channel.yml` и `channel-cleanup.yml` — только `fah-manage-settings`
(с явными `permission-contents: write`, `permission-pull-requests: write`:
это единственная запись этих workflow). Какие репозитории настраивать,
ограничивает `settings.yml`, а не scope токена.

`manage.yml` — осознанное исключение: его основной токен запрашивает явно
`administration: write`, `contents: write`, `issues: read`. Pages вынесен в
отдельный необязательный шаг с `permission-pages: write` и
`continue-on-error`, потому что права Pages у App может не быть и основной
токен из-за этого не должен падать.

## Грабли GitHub, на которые уже наступали

| Факт | Последствие и как обойдено |
|---|---|
| Переменные репозитория `/repos/{repo}/actions/variables` требуют репозиторного права **Variables**, а не Actions | «Actions variables» — другое, org-level право для переменных организации. Был реальный 403: создание репо проходило, шаг variables падал. В манифесте `variables` и `actions` — разные строки; в `repo-new` переменные fail-soft |
| `GET /installation` не существует для installation-токена (404) | Права установки читаются через JWT App (`GET /app/installations`) или практическими пробами — так делает `app_permissions.py` |
| `GET /user/installations` требует PAT, авторизованный к этому App (иначе 403) | Этот endpoint не используется для снятия прав установки harness'ом; нужен user-to-server/PAT-доступ, а не installation-токен |
| 403 на чтении branch protection в приватном репо бесплатной org («Upgrade to GitHub Pro») | `apply.py` пропускает такой репозиторий и продолжает прогон |
| `create-github-app-token` падает целиком при запросе невыданного `permission-*` | Поэтому в `repo-new`/`app-permissions` список прав не задаётся, а Pages в `manage.yml` получает отдельный необязательный токен |

## Доверенный merge meta-edit PR: `manage / harness-edit-merge`

Мета-редактор (`core / harness-edit`) создаёт PR в `fah-work` с label
`harness:meta-edit`, но **не merge'ит** его. Merge выполняет только этот
процесс — он живёт в репозитории доверенных настроек, куда у ворка агента нет
пути (см. `tests/test_immunity.py`).

Workflow `.github/workflows/harness-edit-merge.yml` запускается только вручную.
Инпуты: `pr` (target repo захардкожен: `free-autonomy-harness/fah-work`).
Токен — Admin App (без `permission-*`, как в `spec-merge`): нужен
`Administration: write`, чтобы обойти branch protection (`enforce_admins=false`
в целевых репо), плюс `Pull requests: write` (чтение PR/files и merge),
`Checks` (чтение `meta-review`), `Contents: write` (`update-branch`),
`Variables: read` (kill switch) и `Issues: write` (комментарии в PR).

Двойной гейт (`scripts/harness_edit_merge.py`):

1. **review** — на head SHA PR есть check run `meta-review` с conclusion
   `success` (его ставит независимый LLM-ревьюер в `fah-verify`, P-H2.7b);
2. **guard** — PR несёт label `harness:meta-edit`, меняет ровно один файл из
   allow-list мета-редактора (`scripts/prompt.md` или `memory/playbook.md`),
   и kill switch `HARNESS_META_EDIT_PAUSE` не выключен.

Kill switch: repo variable `HARNESS_META_EDIT_PAUSE` — в репозитории настроек
(через `vars.*`) и/или в целевом репозитории. Значение `"true"` (регистр не
важен) → merger пишет комментарий в PR и выходит **без merge**. Отсутствие
переменной = «не на паузе»; невозможность прочитать переменную (403) —
fail-closed: merge запрещён, потому что состояние kill switch неизвестно.

Конфликт с `main` — один rebase-retry (`update-branch`), как в `spec-merge`.
После rebase merger сверяет отпечаток самой правки (added/removed строки
patch'а): если содержимое изменилось, вердикт ревьюера больше не применим и
merge запрещён (нужен новый review).

Ошибки — в stderr, JSON-лог — в step summary (и артефактом
`harness-edit-merge-result`).

Живые предпосылки: Admin App `free-autonomy-harness-settings` имеет права
`Pull requests: write` и `Checks: read` (подтверждено живыми прогонами:
`pull_requests: write` — run 47627002710, `update-branch` перестал отвечать
403; `checks` — merge мета-правки run 48067435843, App читает check runs).
`manage / app-permissions` сверяет факт с манифестом и падает fail-closed,
если карта установки разойдётся с ним. Если check runs не читаются (403),
merger пишет в PR «merge не выполнен» и **не мержит** (approve-вердикт
ревьюера не помогает: гейт review не пройден).

Если `app-permissions` показывает missing: Org → Settings → GitHub Apps →
`free-autonomy-harness-settings` → Repository permissions →
`Pull requests: read & write`, `Checks: read`.

## Доверенный merge kernel PR: `manage / kernel-merge`

Kernel PR в `fah-core` (ветка `harness/issue-*`, затрагивает kernel-пути:
`guard/`, `publish/`, `verify/`, `.github/`, …) раньше ждали ручного approve.
Теперь `core/publish` при `requires_approval` dispatch'ит два события:
`meta-review` в fah-verify (независимый AI-ревьюер ставит check run
`meta-review` на head SHA) и `kernel-merge` сюда — доверенный мерджер сливает
PR, только если ВСЕ гейты зелёные:

1. review: check run `meta-review` на head SHA = `success`, создан App
   ревьюера (`REVIEWER_APP_ID`, должен отличаться от `MANAGE_APP_ID`);
2. PR идёт из `harness/issue-*` того же репозитория, base = `main`,
   mergeable (при конфликте — один rebase + повтор всех гейтов и fingerprint
   diff). Если содержимое diff после rebase изменилось, merger сам
   dispatch'ит `meta-review` в fah-verify (`repository_dispatch`, payload
   `repo`/`pr`/`head_sha`) и ждёт свежий check run на новом head
   (`--review-wait-seconds`, default 20 минут; в workflow — переменная
   `KERNEL_MERGE_REVIEW_WAIT_SECONDS`). success от reviewer App → merge
   продолжается; reject/timeout или недоступный dispatch (403/404) →
   merge отклоняется с комментарием (fail-closed). Если fingerprint
   не изменился — dispatch не отправляется, действует прежний путь;
3. commit statuses `harness/verify` + `external/verify` = `success` и
   нативный check (`test`) = `success`;
4. kill switches `HARNESS_META_EDIT_PAUSE` и `HARNESS_PAUSED` не включены
   (в репозитории настроек И в целевом репозитории; fail-closed на ошибке
   чтения);
5. PR не трогает immune-пути `manage-settings/` и `verify/`; multi-file PR
   разрешены;
6. terminal give-up: ни PR, ни связанная queue-issue (payload `issue`/
   `issue_repo`, ветка `harness/issue-<N>`) не помечены лейблом
   `harness:give-up`; проверка fail-closed повторяется перед merge, перед
   dispatch свежего meta-review после rebase и перед повторным merge.

Dispatch `meta-review` выбирает поток ревью через
`scripts/review_stream_dispatch.py` (свободный lease-поток `fah-verify`,
fail-closed capacity-ошибка при исчерпании). После успешного merge запускается
post-merge selftest на merge-коммите (`core / selftest`, `mode=fast`,
`ref=<merge SHA>`): failure → `HARNESS_PAUSED=true` + revert merge-коммита
(revert-ветка → PR → admin merge); timeout/недоступность/неудавшийся revert →
fail-closed: pause и exit 4. Target-register PR (`harness/target-register/<alias>`)
идут отдельным строгим сценарием: native `test` + независимый `meta-review` +
ровно один файл `targets/<alias>.yml`.

Actor-гейт: автоматический `repository_dispatch` — только от App harness'а
(`free-autonomy-harness-bot[bot]`, переопределяется переменной
`HARNESS_BOT_ACTOR`), ручной запуск (`workflow_dispatch`) — только от
`HARNESS_OPERATOR`; любой другой actor = fail-closed. Merge выполняется
Admin App (как у meta-edit мерджера); Admin App должен иметь те же права,
что для `harness-edit-merge` (`Pull requests: write`, `Checks: read`, `Contents:
write`, `Statuses: read`, `Variables: read`, `Issues: write`), и быть
установленным на `fah-verify` с `Contents: write` — иначе авто-dispatch
`meta-review` после rebase получит 403/404 и merge будет fail-closed отклонён
с комментарием (workflow выдаёт токену `repositories: fah-core,fah-verify`).
`Checks: read` нужен для чтения check run `meta-review`, `Statuses: read` —
для чтения commit statuses `harness/verify`/`external/verify`,
`Contents: write` — для `update-branch` (rebase) в core.

Выключатель всего контура: переменная `HARNESS_KERNEL_AUTO_MERGE=false` в
core (`vars` publish workflow). Если dispatch невозможен (нет
`MANAGE_TOKEN`/`VERIFY_TOKEN`) или не удался — publish откатывается на
прежний `harness:needs-approval`. Выключатель
`HARNESS_KERNEL_AUTO_MERGE` применяется только к новым dispatch'ам.

## Frozen manual-dev merge: `manage / manual-dev-merge`

`manage / kernel-merge` намеренно ограничен `fah-core`. Для заранее
замороженных dev-PR в leaf/work/core-репозиториях существует отдельный узкий
контур. Он **не** является общим admin-merge и **не** обходом `kernel-merge`:

- workflow имеет только `workflow_dispatch`; входы — `channel_id`,
  `expected_head_sha` и обязательный `lane` (полоса merger'а, `required: true`);
- concurrency: один repository = одна последовательная полоса
  (`manage-manual-dev-merge-<lane>`), разные repository идут параллельно.
  `lane` обязан быть точным каноническим `owner/repo` канала: регистр важен
  (`Owner/Repo` — другая строка и, значит, другая полоса), а пустой `lane` и
  alias-формы отклоняются fail-closed до любых мутаций; fallback-группы
  `default` нет. Полосы делят installation rate limit App'а и review streams
  (lease'ы разрешают гонку), SubQ-ключ один — ёмкость полос не хардкодится;
- dispatch всегда выполняется с `ref=main`: исполняются доверенные workflow и
  скрипт из main. `policy_ref` (опциональный input, default `main`) задаёт ref,
  откуда `manual-dev-channels.yml` читается через contents API **как данные**
  (файл парсится, не исполняется). Non-main `policy_ref` разрешён только для
  self-канала (manage-репо, `allowed_paths` содержит policy-файл) и только
  если запись канала совпадает с main-записью либо это новый `channel_id`;
  любое расхождение существующей записи отклоняется до мутаций. Для обычных
  каналов `policy_ref` обязан быть `main`;
- запускать может `vars.HARNESS_OPERATOR` или trusted merger bot merge-train'а `free-autonomy-harness-settings[bot]`;
- repository, base ref, head ref, номер PR, native checks, issue-контекст и
  path-policy берутся только из `manual-dev-channels.yml`; неизвестное поле,
  неизвестный или disabled канал отклоняются fail-closed;
- merger сам отправляет в `fah-verify` `repository_dispatch` с
  `mode=manual-channel`, `channel_id`, `repo`, `pr`, `head_sha` и issue-контекстом
  (если issue есть);
- вердиктом считается только **новый** check run `meta-review` от
  `REVIEWER_APP_ID` на exact SHA, с `conclusion=success` и `details_url`,
  указывающим на workflow run в `free-autonomy-harness/fah-verify`; старый
  success на том же SHA не переносится;
- native check каждого канала должен быть `completed/success` на exact SHA;
  его App не может совпадать с reviewer или merger App;
- PR не может быть fork; base/head repo, refs, PR number, head SHA и exact
  path-set должны совпасть с frozen policy; universal immune paths —
  `manage-settings/` и `verify/`;
- `HARNESS_PAUSED` должен иметь известное значение `true`/`false` в trusted
  manage-repo и target-repo. Отсутствующая variable, ошибка чтения или мусор
  означают unknown и блокируют merge;
- у канала без owning issue PR title и body обязаны быть non-empty: reviewer
  получает полный контекст из PR; пустой title/body reject'ится до dispatch;
- непосредственно перед merge PR, paths, pause, native checks и fresh review
  перечитываются; merge API получает exact `sha=expected_head_sha`.

Процесс не поддерживает `FORCE_MERGE`, `update-branch`, произвольный repo/PR,
issue close/delete или label mutation.

### Frozen channels

`manual-dev-channels.yml` — не статическая таблица из нескольких записей, а
живой frozen-манифест: на момент обновления (live main 28.12.2026) в нём
**911 каналов** (378 `enabled: true`, 533 `enabled: false` audit-записей);
число растёт автоматически по мере волн. Меняется он только
policy-PR'ами (self-канал `fah-manage-settings-<N>` с `allowed_paths` ровно на
`manual-dev-channels.yml` + `tests/test_manual_dev_merge.py`), обычные PR его
не трогают.

Как устроен enabled-набор:

- id канала — `<репозиторий-без-owner>-<PR>` (self-каналы policy-PR —
  `fah-manage-settings-<N>`); запись хранит repository, base/head ref, PR,
  native checks, issue-контекст и `allowed_paths` (null = весь PR);
- `enabled: true` — только каналы текущей открытой merge-волны: все они
  указывают на открытые PR и на канонические репозитории `fah-*`. Инвариант
  «enabled-множество = ровно текущая волна» и точный frozen-набор проверяет
  guard-тест `tests/test_manual_dev_merge.py` (`--offline --strict` в CI-джобе
  `channel-policy` для PR, меняющих policy-файлы);
- `enabled: false` — audit-записи merged/closed/superseded каналов; они не
  удаляются и не переписываются (история). Старые имена `harness-*`
  встречаются только в disabled audit-записях: 11 записей со старым
  `repository` (`harness-core`/`harness-work`:
  `core-238/240/241/253/254/255/261` + `harness-work-8/9/10/11`) и 11
  записей с channel_id `harness-*`
  (другой набор: `harness-work-8..17` + `harness-console-18/19`; пересечение
  4 записи), объединение — 18 уникальных disabled-записей. Это замороженный
  аудит, а не живые каналы; enabled-записей со старыми именами нет.
  `manual-dev-channels.yml` — policy-файл: правится только через
  policy-PR/автоматику, руками его не редактируют.

Как генерируется/сопровождается (скрипты — `scripts/`):

- `channel_gen.py scan` — read-only кандидаты по открытым PR (exact Files API,
  native checks на head SHA, mergeable); `channel_gen.py check` — live-аудит
  манифеста против GitHub (дубли, enabled на merged/closed, drift, guard);
  `check --offline --strict` — статический CI-гейт;
- `channel_gen.py add --repo R --pr N ... --write` — добавить канал(ы) с
  точным отсортированным `allowed_paths` и правкой guard-теста (батч
  all-or-nothing, dry-run по умолчанию);
- `channel_gen.py self --pr N --write` — self-канал policy-PR
  (`fah-manage-settings-<N>`, ровно два policy-файла, `head_ref` = ветка PR);
- `channel_gen.py cleanup --write` — выключить enabled-каналы на
  merged/closed PR (`enabled: false` + audit-комментарий; backlog-маркер или
  `--allow-backlog` оставляют канал enabled и видны как W-BACKLOG; ошибка API
  не трактует канал как мёртвый; после записи — авто-revert из бэкапа при
  любой ошибке);
- `auto_channel.py` — `manage / auto-channel`: `extract`/`apply`/`apply-all`
  proposal'ов merge-train (live head сверяется заново; ветка `auto/channel/*`,
  PR, `channel_gen self` последним блоком, offline strict gate) и `lifecycle`
  открытых auto-PR (dirty/behind → merge main/пересборка; нежизнеспособный
  канал → закрыть с audit-комментарием);
- `channel_cleanup.py` — `manage / channel-cleanup`: `run [--dry-run] [--json]`
  (запись по умолчанию; `--dry-run` — только аудит),
  pause-gate `HARNESS_PAUSED` (только явный `false` разрешает запись), ветка
  `auto/channel-cleanup`, идемпотентность по набору каналов, PR с
  audit-таблицей и machine-маркером; сам не мержит и не диспатчит;
- `merge_train.py` — `manage / merge-train`: read-only обход enabled-каналов,
  гейты (open, non-draft, native checks success на exact SHA, mergeable,
  `HARNESS_PAUSED=false` в manage и target, path-set, отсутствие открытого
  policy-PR на канал), затем `workflow_dispatch manage / manual-dev-merge` с
  `channel_id` + `expected_head_sha` + `lane` (= repository канала) не больше
  `HARNESS_MERGER_LANE_CONCURRENCY` (default 1) на lane; дедуп по active run;
  self-retry внутри прогона (`HARNESS_TRAIN_RETRY_*`) из-за коалесинга cron;
  порядок готовых каналов — `snap_priority.py` (Snap-приоритизация через
  decision-слой, kill-switch `HARNESS_SNAP_DECISIONS=0`; при выключенном/
  недоступном Snap — детерминированный порядок `channel_id`); при
  `HARNESS_AUTO_CHANNELS=1` кладёт proposal новых каналов в artifact
  `merge-train-plan.json` (`auto_channels.proposed`), который применяет
  `manage / auto-channel`.

Live-пример исторических заметок (audit-записи, все `enabled: false`):
`fah-shell-2` намеренно требует `base_ref=main` (stacked PR на ветку PR #1
должен быть перестроен на `main`, затем новый exact SHA и новый review);
`harness-work-9` (test-user request ledger, ныне канонический `fah-work`) не
имеет owning issue — полный контекст в PR body (title/body non-empty); issue
`#236` намеренно не используется (blocked duplicate-quarantine marker, не
владелец задачи); frozen path-set канала — ровно 6 файлов (`scripts/test_user.py`,
`scripts/test_user_requests.py`, `tests/test_test_user.py`,
`tests/test_test_user_requests.py`, `.github/workflows/test-user.yml`,
`docs/agent-guide.md`); `fah-verify-1` (PR #7) выключен как merged.

### Операторские prerequisites / bootstrap limitations

1. Исторический `fah-verify-1` (PR #7) — disabled audit-запись; manual-channel
   bridge и reviewer в `fah-verify` live, поэтому gating по нему больше не
   действует (для нового канала нужен свежий meta-review на exact SHA, иначе
   merge fail-closed).
2. В `fah-manage-settings` нужны secrets `MANAGE_APP_ID`,
   `MANAGE_APP_PRIVATE_KEY`, `REVIEWER_APP_ID`; reviewer и manager обязаны быть
   разными App. `REVIEWER_APP_ID` должен совпадать с App, которым `fah-verify`
   публикует `meta-review`.
3. Нужна variable `HARNESS_OPERATOR` с login оператора. В manage-repo и в
   каждом target-repo нужна `HARNESS_PAUSED` со значением `false` (или `true`
   для явной остановки); отсутствие считается unknown и запрещает merge.
4. Admin App должен быть установлен на репозитории каналов: `fah-core`,
   `fah-work`, `fah-console`, `fah-shell`, `fah-docs`, `fah-verify`, `dev-oauth`,
   `fah-manage-settings`, `fah-connection` и `fah-proxy` (ровно этот список в
   `repositories:` workflow) и
   иметь фактические права на merge/dispatch/read checks/statuses/variables.
   Token workflow ограничен этими репозиториями.
5. Оператор передаёт exact текущий 40-символьный SHA выбранного PR. Старый
   SHA, форк, изменившийся head/ref/path или неполный PR-files list блокируют
   merge.

Live bootstrap и live merge не выполняются этой реализацией: workflow
создаёт GitHub App installation token только на своём runner и не имеет права
заменить UI-выдачу App permissions/secrets.

## Автоматика каналов: `manage / merge-train`, `auto-channel`, `channel-cleanup`

Три workflow вокруг `manual-dev-channels.yml`; ни один из них не мержит и не
обходит гейты `manual-dev-merge`: все они только готовят policy-PR или
dispatch'ат доверенный merger по exact SHA, а merge проходит обычным гейтом
(native CI + meta-review + trusted merger).

- **`manage / merge-train`** (`.github/workflows/merge-train.yml`,
  `scripts/merge_train.py`). Триггеры: `workflow_run` завершения
  `manage / manual-dev-merge` и `ci`, `repository_dispatch
  producer-complete`, cron `*/15 * * * *`, ручной `workflow_dispatch`
  (`dry_run` default `true`). Read-only оценивает enabled-каналы и делает
  `workflow_dispatch` `manage / manual-dev-merge` (`channel_id`,
  `expected_head_sha`, `lane` = repository канала, `policy_ref`) в свободные
  полосы: не больше `HARNESS_MERGER_LANE_CONCURRENCY` (default 1) dispatch'ей
  на lane за цикл, активные run'ы читаются по run-name, повторный dispatch по
  active run дедуплицируется. Гейты train'а: open/non-draft, native checks =
  success на exact SHA, mergeable/чистый path-set, `HARNESS_PAUSED` известен и
  не `true` в manage и target-репо, нет открытого policy-PR на тот же канал
  (иначе deadlock/дубль). Retry-политика декларативна: дефолты из
  `fah.config.yml` (`merge.retry`) + env `HARNESS_MAX_*`/`HARNESS_RETRY_*`,
  `HARNESS_TRAIN_RETRY_BUDGET_SECONDS`/`..._INTERVAL_SECONDS` (self-retry
  внутри прогона, т.к. GitHub коалесит частый cron). Приоритет готовых
  каналов — `scripts/snap_priority.py` (Snap через decision-слой, kill-switch
  `HARNESS_SNAP_DECISIONS=0`; при недоступности Snap — детерминированный
  порядок `channel_id`). Токены разделены: `GITHUB_TOKEN` — все чтения,
  Admin App — только POST/dispatch, отдельный read-only App-токен
  (`administration: read`) для branch protection. При `HARNESS_AUTO_CHANNELS=1`
  кладёт proposal'ы новых каналов в artifact `merge-train-plan.json`.
- **`manage / auto-channel`** (`.github/workflows/auto-channel.yml`,
  `scripts/auto_channel.py`). Триггер: `workflow_run` завершения
  `manage / merge-train` на `main`. Сначала `auto_channel.py lifecycle` по
  открытым auto-PR (ветка `auto/channel/*`, маркер `[auto-channel]`):
  свежий clean не трогается, dirty/behind — merge `main` или пересборка на
  свежем `main`, self-канал перегенерируется, offline strict gate; канал
  больше нельзя перенести — PR закрывается с audit-комментарием; дубликаты
  закрываются. Затем `auto_channel.py apply-all --plan` по artifact
  merge-train-plan: для каждого proposal заново сверяет live head, пропускает
  открытый policy-PR на тот же канал, иначе ветка от `origin/main`, `channel_gen
  add --write` + offline strict gate, commit/push, PR, `channel_gen self --pr N
  --write` (self-канал — последним блоком), снова gate. Уважает
  `HARNESS_PAUSED` (только явный `false` разрешает запись). Сам не мержит.
- **`manage / channel-cleanup`** (`.github/workflows/channel-cleanup.yml`,
  `scripts/channel_cleanup.py`). Триггеры: cron `43 3 * * *` (ежедневно) и
  `workflow_dispatch` (`dry_run` default `true`). Владелец: харнес сам
  выключает мёртвые каналы. Поток: pause gate `HARNESS_PAUSED` (true → no-op,
  неизвестен → fail-closed), `channel_gen cleanup` dry-run (enabled-каналы на
  merged/closed PR; backlog-маркер/disabled-записи не трогаются, 404 по
  репозиторию = `E-STALE-REPO`, ошибка API не превращается в «мёртвый» канал),
  нет целей → no-op (пустой PR не создаётся), открытый cleanup-PR с тем же
  набором → no-op; иначе ветка `auto/channel-cleanup` от свежего
  `origin/main`, `cleanup --write` (манифест + guard exact-set), offline strict
  gate, PR с audit-таблицей и machine-маркером, `channel_gen self --pr N
  --write` (ровно два policy-файла, head_ref = ветка PR). Не мержит.

Оба policy-PR-контура (auto-channel и channel-cleanup) меняют только
`manual-dev-channels.yml` + `tests/test_manual_dev_merge.py` и проходят
штатный гейт; ручное редактирование policy-файла — не штатный путь.

## Decision-слой и выбор потока ревью

Служебные скрипты, на которые опираются merge-контуры:

- `scripts/fah_config.py` — identity-карта репозиториев: `REPO_ANCHOR`
  (`owner`/`repos`) и `REPO_MAP_SHA256`-пин для `fah.config.yml`; любой
  потребитель имён идёт через `canonical_repo()` (дрейф = fail-closed
  `RepoConfigError`). `config_sync.py` сверяет тот же shared-блок (включая
  shared-секции `api_keys`/`model_templates`, `_SHARED_SECTIONS`) в остальных
  репо.
- `scripts/decision_model.py` — клиент decision-слоя Snap (NVIDIA Nemotron
  через OpenAI-совместимый chat-completions): модель отвечает только на
  объявленные вопросы (`noul`/`choice`/`score`) вероятностями, не свободным
  текстом; конфиг — `fah.config.yml` (`models.snap`), env-override
  `HARNESS_DECISION_BASE_URL`/`_MODEL`/`_TIMEOUT` (старые `SUBQ_*` —
  deprecated-fallback с warning), значение ключа никогда не логируется.
  Ретраи только 429/5xx в пределах timeout; `finish_reason=length` — явная
  ошибка. Пороги и действия остаются за кодом; недоступность модели →
  детерминированный fallback вызывающего.
- `scripts/snap_priority.py` — ранжирование готовых каналов merge-train:
  `rank_ready()` возвращает только перестановку `candidate_ids` либо `None`
  (Snap выключен/недоступен/не прошёл пороги → merge-train сохраняет порядок
  `channel_id`). Отправляет только policy-метаданные канала (без SHA/title/
  body/токенов), kill-switch `HARNESS_SNAP_DECISIONS=0`, таймаут
  `SNAP_PRIORITY_TIMEOUT` (default 15с).
- `scripts/review_stream_dispatch.py` — выбор свободного потока ревью для
  `repository_dispatch meta-review`: NVIDIA-потоки 1–4 и 6 (Nemotron 3.5
  Super) и поток 5 (резерв FreeLLMAPI), источник правды —
  `fah-verify: scripts/review_streams.py` (`review.streams` в
  `fah.config.yml`). Занятость считается по фактическим lease check-run
  `meta-review-stream-lease` на закреплённом anchor-коммите `fah-verify`
  (не по count-аппроксимации); канон — lowest-numbered free stream.
  Исчерпание всех потоков не маскируется: dispatch уходит без stream-полей, и
  ревьюер даёт явную fail-closed capacity-ошибку. Ошибка API → `None`
  (dispatch без stream, поток выберет ревьюер); мусорный payload —
  `ReviewStreamPayloadError` (fail-closed). Используется
  `kernel_merge.py` и `manual_dev_merge.py`.

## Синхронизация identity-карты: `manage / config-sync`

Workflow `.github/workflows/config-sync.yml` + `scripts/config_sync.py`
разносит shared-блок `fah.config.yml` (owner/repos/repo_aliases +
`REPO_MAP_SHA256`-пин и литералы в пин-тесте, а также shared-секции
`api_keys` и `model_templates`, `_SHARED_SECTIONS`) из этого репо в остальные.
Триггеры: push в `main` по `fah.config.yml` и ручной `workflow_dispatch`
(`dry_run` default `true` — только `check-all` дрейфа). При apply
(`apply-all`) в каждый изменившийся репо (core, work, verify, shell, console,
connection, docs; manage — источник) открывается/обновляется PR с ветки
`config-sync/<source-sha-12>` (12 символов `SOURCE_SHA`) обычным гейтом
(native CI + meta-review + trusted merger по exact SHA). Runtime-доступа к этому репо нет: дрейф ловит
`check-all` и `canonical_repo()` лоадеров в самих репо (fail-closed).
Уважает `HARNESS_PAUSED=true` (no-op). Workflow сам не мержит и не
диспатчит merger.

## Создание репо под задачу: `manage / repo-new`

Workflow `.github/workflows/repo-new.yml` запускается только вручную. Инпуты:
`mode` (`test`, `create`, `delete`), `name`, `alias`, `template`
(`vite` или `leaf`, без default: обязателен для `mode=create` — пустой/неизвестный
шаблон отклоняется до любых изменений; для `mode=test` и `mode=delete` не нужен),
`description`, `private` (по умолчанию `false`). Он чекаутит `fah-core` в `core-checkout` и вызывает
`scripts/repo_bootstrap.py`; библиотека создания репо находится в core
(`core-checkout/scripts/repo_new.py`) и подключается через `--core-scripts`.

| Режим | Что делает |
|---|---|
| `test` | Смоук: создаёт приватный `harness-test-<UTC-timestamp>`, ставит лейблы `harness:task`, `harness:backlog`, `harness:active`, переменную `HARNESS_TARGET` и issue «Harness: тест создания репо», затем удаляет репозиторий тем же токеном. При ошибке в середине репозиторий всё равно удаляется: сироты `harness-test-*` в org не остаются. Ошибка — exit 1 |
| `create` | Рабочее репо под задачу. Обязательны `name` и `alias`; имя валидируется библиотекой core. План `plan_repo_bootstrap` печатается в лог, затем создаётся репозиторий и применяются шаги плана: settings (`PATCH /repos/{full}`) → labels → variables → первое issue. **Первое issue создаётся в `fah-core`** с `harness:task` и `target:<alias>`, а не в новом target-репо: dispatcher читает очередь только в core. Репозиторий не удаляется |
| `create` + `template=leaf` | Служебный лист (хроника, интеграции): репозиторий **public** с `auto_init` (default-ветка с README) + Pages «Deploy from a branch» (ветка `main`, путь `/`). Без первого issue, без target-лейблов/variables и без манифеста `core/targets/<alias>.yml`: у листа нет очереди задач, контент публикуется только доверенными PR из core. `alias` необязателен, `private` игнорируется (лист публичный) |
| `delete` | Удаляет репозиторий по `name` (`DELETE /repos/{org}/{name}`); префикс `org/` в имени отбрасывается. Используется для чистки сирот |

`create` идемпотентен: повторный запуск для уже существующего репо не падает.
GitHub отвечает 422 «name already exists» — bootstrap пишет `repo already
exists, continuing with idempotent settings`, проверяет, что owner/name
совпадают с ожидаемым target'ом (иначе **fail-closed**: чужой репозиторий не
трогаем), и применяет только идемпотентные шаги (settings, homepage, Pages,
labels, variables). `initial_commit` в существующем репо с ветками
пропускается (`skipped: repo already exists`) — чужой README не
перезаписывается; пустой репо без веток README всё ещё получает. В
результате `repo_status` различает `created` и `exists`, а `homepage` —
`updated`/`exists`.

Режим `test` — намеренное исключение: его временное smoke-issue создаётся во
временном репозитории, чтобы проверить право Issues перед удалением. Боевые
задачи всегда живут в `fah-core`; target-репозиторий хранит код, PR и
`SPEC.md`. После `create` нужны манифест `core/targets/<alias>.yml`, запись
`settings.yml` (protection/Pages), первый зелёный PR, затем доверенный
`core / scaffold` для Pages workflow (на пустом репо без `package.json`
scaffold fail-closed). Поэтому Done when первого issue — только локально
проверяемые критерии (`npm ci`/`typecheck`/`test`/`build`, `dist`,
`@playwright/test` + lockfile); живой URL дан в теле как справка.

Репо очереди задач задаёт сам план core (дефолт `<org>/fah-core`), а
`apply_plan` берёт его из шага `first_issue` (`step["repo"]`). Если checkout
core устарел (в `plan_repo_bootstrap` нет параметра `issue_repo`), bootstrap
падает с понятной ошибкой, а не молча создаёт issue в target-репо. Для
`template=leaf` проверки свои: checkout core без шаблона `leaf`, без
`auto_init` в `create_repo` и без метода `enable_pages_from_branch` —
понятная ошибка до создания репозитория (иначе получился бы target-репо
вместо листа или лист без default-ветки).

Для создания/удаления и настроек нужны `administration: write`, для issue —
`issues: write`. Переменные репозитория требуют отдельного репозиторного права
**Variables** и сделаны fail-soft: если права нет, переменная пропускается с
причиной (`skipped: ...`, ошибки попадают в `variable_errors`), а bootstrap
продолжается. Недостающее право рапортует `manage / app-permissions` — после
его выдачи в UI ничего в workflow править не нужно.

Результат печатается в stdout JSON и сохраняется в `bootstrap-result.json`
(артефакт `bootstrap-result`). Смоук-репозитории исключены из автоматической
защиты веток через `exclude_prefixes: [harness-test-]` в `settings.yml`.

## Разовый bootstrap: Admin App

Создать App полностью по API нельзя — нужен один клик человека. Манифест уже
подготовлен в `bootstrap/app-manifest.yml` (там же файл-источник прав для
самопроверки).

```bash
python3 bootstrap/manifest_url.py
```

Откройте напечатанную ссылку → **Create App**. Затем:

1. Скачайте private key (`Generate a private key`) — файл `.pem`.
2. Запомните **App ID** (это число, не client ID).
3. В `Settings → Install App` установите App на организацию с доступом ко всем
   репозиториям (`repository_access: all` в манифесте; новые репозитории должны
   подхватываться автоматически).
4. Добавьте **организационные** секреты (Organization settings → Secrets and
   variables → Actions → New organization secret), с видимостью
   **Selected repositories → `manage-settings`**:
   - `MANAGE_APP_ID` — числовой ID приложения;
   - `MANAGE_APP_PRIVATE_KEY` — **полное содержимое** `.pem` с реальными переносами строк.

   Имена `APP_ID`/`APP_PRIVATE_KEY` заняты старым ботом в `fah-core` и
   `fah-work` — их не трогаем.

Эквивалентно через `gh` (организационные секреты):

```bash
gh secret set MANAGE_APP_ID --body '<id>' --org free-autonomy-harness --repos manage-settings
gh secret set MANAGE_APP_PRIVATE_KEY < key.pem --org free-autonomy-harness --repos manage-settings
```

Проверить ключ локально:

```bash
openssl pkey -in key.pem -noout -check
```

Ротация ключа и смена прав App всё равно делаются в UI — это ограничение GitHub,
обойти его харнес не может. После смены прав факт проверит `manage /
app-permissions` и запишет результат в дневник.

## Почему отдельный App

Admin App нужен `administration: write` (защита веток, создание репо),
`contents: write` (ветки, rebase), `pull_requests: write` (merge),
`checks` (read) и `statuses: read` (вердикт и commit
statuses), `issues: write`, `variables: write` (read входит в write). Если бы эти права были у
`free-autonomy-harness-bot`, модель из `work/agent` потенциально могла бы
менять защиту веток. Разделение ключей не даёт рантайм-агенту админских прав.

Токен выдаётся `actions/create-github-app-token@v2`. `owner` передан во всех
workflow; `repositories` задан только там, где scope надо сузить
(`kernel-merge` → `fah-core,fah-verify`, `harness-edit-merge` →
`fah-work`, `manual-dev-merge` → frozen-репозитории каналов). В
`repo-new`/`app-permissions`/`spec-merge` `repositories` нет — токен действует
на все репозитории установки Admin App, а не только на `manage-settings`.
Список `settings.yml` ограничивает то, что меняет код, но не scope самого
токена. Это осознанно для discovery новых репозиториев и для работы
`repo-new` с только что созданным репозиторием; учитывайте при аудите прав.

## Устаревшее (не использовать)

- Старые имена `harness-core` / `harness-work` / `harness-console` заменены на
  `fah-core` / `fah-work` / `fah-console` (CV156); в живых конфигах, коде и
  документах их быть не должно. Исключение — disabled audit-записи в
  `manual-dev-channels.yml` (`enabled: false`, исторические литералы): 11 со
  старым `repository` (`harness-core`/`harness-work`), 11 с channel_id
  `harness-*` (набор другой), объединение — 18 уникальных; они не активны и
  не переписываются; enabled-записей со старыми именами нет.
- sandbox/lab удалены 2026-12-09 (манифесты архивные, `enabled: false`).
- Gemini заменён на одну `NVIDIA_API_KEY` (CV148).
- Ручной merge не norma: авто-merge контуром AI-review + trusted merger;
  `harness:needs-approval` — только fallback, когда контур недоступен.

## Локальная проверка

```bash
python3 -m py_compile scripts/*.py bootstrap/manifest_url.py
python3 -m unittest discover -s tests
python3 scripts/channel_gen.py check --offline --strict
python3 scripts/harness_config.py harness.yml --owner free-autonomy-harness
python3 - <<'PY'
from pathlib import Path
import yaml
print(yaml.safe_load(Path('settings.yml').read_text())['version'])
print(yaml.safe_load(Path('bootstrap/app-manifest.yml').read_text())['name'])
PY
```
