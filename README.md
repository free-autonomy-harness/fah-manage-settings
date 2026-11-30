# manage-settings

Это **не** writer кода. Это declarative-настройка GitHub для организации
`free-autonomy-harness`: рабочие ветки по задачам и защита веток. Служебные
лейблы создаёт `core` (`bootstrap_labels.py` и `dispatch.py`), не этот репозиторий.

Роли:

- `work` — единственный, кто пишет код (модель в контейнере, патч артефактом).
- `core` — выбирает задачу, запускает `work`, проверяет патч, создаёт и мержит PR. Код не пишет.
- `manage-settings` (здесь) — меняет только настройки GitHub через API. Код не пишет.

## Желаемое состояние

`settings.yml` — единственный источник истины. Там перечислены:

- `discover_repositories` / `exclude_repositories` / `default_protection` — новые
  репозитории организации подхватываются автоматически (раз в 30 минут по cron)
  и получают защиту `main` по умолчанию; `manage-settings` исключён;
- `repositories` — репозитории с индивидуальными правилами защиты их `main`
  (contexts, PR, force push, deletions);
- `targets` — соответствие `target:<alias>` / `[alias]` из issue и реального репозитория;
- `task_repo` / `task_label` — где искать задачи (`harness-core`, `harness:task`).

## Что делает `manage / settings`

1. Применяет branch protection из `settings.yml` (идемпотентно: если совпадает — ничего не меняет).
2. Для каждой открытой `harness:task` создаёт в целевом репо рабочую ветку
   `harness/issue-<номер>` от текущей default branch, если её ещё нет.
3. Для закрытых задач с `harness:done` удаляет такую ветку.
4. Если открытых задач нет — пишет `no harness:task issues; nothing to do` и завершается с кодом 0.

Запуск: вручную `workflow_dispatch` или по расписанию каждые 30 минут. Кнопок с параметрами нет.

## Разовый bootstrap: Admin App

Создать App полностью по API нельзя — нужен один клик человека. Подготовил манифест.

```bash
python3 bootstrap/manifest_url.py
```

Откройте напечатанную ссылку → **Create App**. Затем:

1. Скачайте private key (`Generate a private key`) — файл `.pem`.
2. Запомните **App ID** (это число, не client ID).
3. В `Settings → Install App` установите App на организацию с доступом к
   `harness-core`, `harness-work`, `harness-sandbox`, `harness-verify`.
4. Добавьте **организационные** секреты (Organization settings → Secrets and
   variables → Actions → New organization secret), с видимостью
   **Selected repositories → `manage-settings`**:
   - `MANAGE_APP_ID` — числовой ID приложения;
   - `MANAGE_APP_PRIVATE_KEY` — **полное содержимое** `.pem` с реальными переносами строк.

   Имена `APP_ID`/`APP_PRIVATE_KEY` заняты старым ботом в `harness-core` и
   `harness-work` — их не трогаем.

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
обойти его харнес не может.

## Почему отдельный App

Токен `manage-settings` имеет `administration: write` и `contents: write`. Если бы эти права
были у `free-autonomy-harness-bot`, модель из `work/agent` потенциально могла бы менять
защиту веток. Разделение ключей не даёт рантайм-агенту админских прав.

Токен выдаётся `actions/create-github-app-token@v2` на 1 час. В `manage.yml`
передан `owner`, но **не передан `repositories`** — значит токен действует на
все репозитории установки Admin App, а не только на `manage-settings`. Список
`settings.yml` ограничивает то, что меняет код, но не scope самого токена.
Это осознанно для discovery новых репозиториев; учитывайте при аудите прав.

## Локальная проверка

```bash
python3 -m py_compile scripts/gh.py scripts/apply.py bootstrap/manifest_url.py
python3 - <<'PY'
from pathlib import Path
import yaml
print(yaml.safe_load(Path('settings.yml').read_text())['version'])
PY
```
