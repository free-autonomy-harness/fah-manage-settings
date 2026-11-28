# manage-settings

Это **не** writer кода. Это declarative-настройка GitHub для организации
`free-autonomy-harness`: ветки, защита веток, служебные лейблы и рабочие ветки по задачам.

Роли:

- `work` — единственный, кто пишет код (модель в контейнере, патч артефактом).
- `core` — выбирает задачу, запускает `work`, проверяет патч, создаёт и мержит PR. Код не пишет.
- `manage-settings` (здесь) — меняет только настройки GitHub через API. Код не пишет.

## Желаемое состояние

`settings.yml` — единственный источник истины. Там перечислены:

- `repositories` — репозитории и правила защиты их `main` (contexts, PR, force push, deletions);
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
   `harness-core`, `harness-work`, `harness-sandbox`.
4. В `manage-settings → Settings → Secrets and variables → Actions` добавьте:
   - `APP_ID` — числовой ID приложения;
   - `APP_PRIVATE_KEY` — **полное содержимое** `.pem` с реальными переносами строк.

Эквивалентно через `gh`:

```bash
gh secret set APP_ID --body '<id>' -R free-autonomy-harness/manage-settings
gh secret set APP_PRIVATE_KEY < key.pem -R free-autonomy-harness/manage-settings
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

Токен выдаётся `actions/create-github-app-token@v2` на 1 час и дополнительно ограничен
списком репозиториев и минимальным набором permission.

## Локальная проверка

```bash
python3 -m py_compile scripts/gh.py scripts/apply.py bootstrap/manifest_url.py
python3 - <<'PY'
from pathlib import Path
import yaml
print(yaml.safe_load(Path('settings.yml').read_text())['version'])
PY
```
