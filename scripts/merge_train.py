#!/usr/bin/env python3
"""Автономный merge-train для manual-dev каналов с планированием по полосам.

Train ничего не мержит сам. Он читает frozen ``manual-dev-channels.yml``,
находит каналы, заведомо готовые к trusted merge, и делает ``workflow_dispatch``
workflow ``manage / manual-dev-merge`` с теми же входами, что и ручной запуск:
``channel_id`` + exact ``expected_head_sha`` + ``lane`` (= repository канала,
чтобы merger шёл в последовательной полосе этого repository) + ``policy_ref``
(откуда merger ЧИТАЕТ policy как данные).
Workflow всегда диспатчится с ``ref=main``: исполняются доверенные workflow и
скрипт из main, а ветка policy-PR не даёт исполняемого кода. Все real гейты
(fresh meta-review, native checks, paths, pause, TOCTOU, сверка policy_ref с
main, сам merge) остаются внутри ``scripts/manual_dev_merge.py``; train
только решает, стоит ли будить merger, и не создаёт собственных статусов.

Планирование по полосам: у ``manual-dev-merge`` concurrency group
``manage-manual-dev-merge-<lane>`` (cancel-in-progress: false), поэтому
разные repository идут параллельно, а runs одной полосы выполняются
последовательно. Train читает run-name активных runs
(``manual-dev-merge <lane> <channel_id> <sha>``) и за цикл диспатчит в
каждую lane не больше ``HARNESS_MERGER_LANE_CONCURRENCY`` каналов
(default 1 -- прежнее поведение): готовые каналы разных repository
стартуют одновременно, а в одном repository при лимите 2 второй PR
встаёт в очередь полосы, пока первый run ещё active. Один и тот же
PR/head SHA за цикл не диспатчится дважды. Перед POST dispatch'а канал
дедуплицируется по channel_id: если для него уже есть active run
(queued/in_progress/...), повторный dispatch не делается -- lane-лимит
такой случай не ловит (лимит > 1, гонка двух train-прогонов), а второй run
после успешного merge падает «PR не open». Active run без
распознаваемого lane (старый workflow без run-name) консервативно
блокирует ВСЕ lane. Следующий цикл запускается событием завершения
merger'а, частым heartbeat'ом завершения `ci` или cron-watchdog'ом.

Ограниченный self-retry (GitHub коалесцирует частые schedule-запуски, а
event-driven триггеры -- завершение merger'а и heartbeat `ci` -- могут
молчать, пока ничего не происходит): если цикл ничего не
диспатчил, но есть канал в НЕ терминальном состоянии, train ждёт
``HARNESS_TRAIN_RETRY_INTERVAL_SECONDS`` (default 120) и переоценивает
только такие каналы, пока не истечёт ``HARNESS_TRAIN_RETRY_BUDGET_SECONDS``
(default 900; 0 выключает). Терминальные состояния -- PR merged/закрыт,
pause и SHA, только что обработанный merger'ом. Любой реальный event
отменяет ожидание (concurrency cancel-in-progress).

Режимы запуска (workflow ``merge-train.yml``):

* ``workflow_run`` completed от ``manual-dev-merge`` -- event-driven
  продолжение цепочки; default = apply;
* ``workflow_run`` completed от ``ci`` -- частый heartbeat (GitHub
  коалесцирует schedule); только будит цикл, SHA не исключает; default =
  apply;
* ``schedule`` */15 -- fallback-watchdog; workflow явно передаёт --apply;
* ``repository_dispatch`` ``producer-complete`` -- trusted producer
  (verify-pr/external) завершился; default = apply ТОЛЬКО для валидированного
  payload'а (``repository``/``pr``/``head_sha``), неизвестный event_type или
  битый payload = dry_run (fail-closed). Payload advisory: решения train
  заново выводит из API-чтений под обычными гейтами, а не из него;
* ``workflow_dispatch`` -- ручной запуск; default = dry-run, реальный
  dispatch только при явном ``dry_run=false``. Разрешён только с default
  branch (``refs/heads/main``): dispatch с ветки исполнял бы её код с
  секретами, поэтому такой запуск fail-closed (плюс job-guard в workflow).

Готовность канала (fail-closed, всё перечисленное обязательно):

1. канал ``enabled: true`` в frozen policy;
2. PR открыт, не draft, не merged, repository/base/head/PR/SHA совпадают с
   каналом (reuse ``manual_dev_merge.validate_pr``);
3. ``HARNESS_PAUSED`` известен и не true (manage-repo + target-repo);
4. Files API отдаёт полный список, literal paths PR == ``allowed_paths``
   (или проходят проверки канала при ``allowed_paths: null``);
5. каждый native check канала -- completed success на exact head SHA от
   App, не являющегося reviewer/merger;
6. нет cached reject meta-review на exact SHA; ``unavailable`` допускает
   ограниченное число автоматических повторов на SHA (лимит
   ``HARNESS_MAX_UNAVAILABLE_RETRIES``, default 2). Лимит считает
   unavailable-run'ы подряд после последнего успешного meta-review на exact
   SHA: свежий success (recovery-proof) сбрасывает счётчик, новый head SHA
   начинает счёт заново, cached reject не сбрасывает и не ретраится;
7. required producer commit-statuses (``harness/verify``/``external/verify``,
   которые реально требует live branch protection) на exact SHA в success;
   missing при известном mapping -- dispatch producer'а вместо merger'а,
   pending/failure/неизвестное состояние -- skip, mapping None или
   недоступная protection без mapping -- честный skip с причиной;
8. в lane канала меньше ``HARNESS_MERGER_LANE_CONCURRENCY`` active
   (queued/in_progress) runs ``manual-dev-merge`` (default 1); active run
   без распознаваемого lane блокирует все lane (консервативно);
9. по истории runs с этим ``expected_head_sha`` нет уже merged/success
   dispatch'а и нет нерассмотренного failure; повтор разрешён только после
   unavailable или одного failure до meta-review в пределах лимита;
10. actor, которым будет запущен merger, допускается его operator gate
    (``HARNESS_OPERATOR`` или trusted bot ``MERGER_BOT_ACTOR``), иначе apply
    отказывается до dispatch'а;
11. непосредственно перед POST PR перечитывается: head SHA обязан совпасть с
    решением; для self-канала policy-запись ветки на exact head SHA сверяется
    с live main-записью по всем полям (расхождение -> skip). Новая
    self-запись, которой в main ещё нет, допускается только bootstrap-путём:
    merger получает ветку как данные policy_ref и сам валидирует строгую
    форму записи, native checks, meta-review и exact SHA до мутаций
    (fah-manage-settings#86).

Повторы (T133(3) PR-M1) ограничены декларативной политикой: cap'ы из
``fah.config.yml`` ``merge.retry`` / repository variables и счётчик попыток
per (channel, pr, exact head SHA, stage) в DispatchRecord (result-artifact
merger'а), поэтому счётчик переживает тики train. Классы: meta-review
``unavailable``/``stale`` -- одна стадия, не больше ``HARNESS_MAX_MERGER_
ATTEMPTS`` merger-попыток (default 2 = 1 повтор); ``reject`` -- merge не
повторяется на том же SHA (нужен новый head), но merger диспатчится ровно
один раз на (channel, pr, SHA), чтобы эмитнуть review-fix spec (без merge);
failure до review -- ``HARNESS_MAX_PRE_REVIEW_
RETRIES``; failure после review с ``error_class`` infra/retryable --
``HARNESS_MAX_MERGE_FAILURE_RETRIES``, owner/content -- 0; native rerun
только для ``HARNESS_NATIVE_RETRYABLE_CONCLUSIONS`` (cancelled/timed_out/
startup_failure, ``failure`` не ретраится); producer -- только
[infra]/timeout/429 и stale pending по TTL, бюджет попыток -- per exact head
SHA в окне ``HARNESS_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES`` (исчерпание на
одном head -- non-terminal deferred, не смерть задачи: новый head получает
свежий бюджет, тот же head пересматривается после cooldown). 403/429 выдерживают backoff
(Retry-After или экспонента с капом), а не tight-retry. Каждое решение
пишется строкой (channel, pr, sha, stage, attempt, cap, class, action).

Авто-каналы (T133(2), декларативный флаг ``HARNESS_AUTO_CHANNELS`` со
значением 1/true/yes/on; отсутствие/мусор = прежнее поведение off): после
оценки каналов train read-only сканирует открытые PR тех repository, что уже
есть в policy, и для готового PR БЕЗ канала (open/non-draft/base main/
mergeable, native checks success на exact head, независимый meta-review
approve на exact head, запись отсутствует в live main и открытых policy-PR)
формирует policy-драфт через ``channel_gen add`` + offline strict gate.
Предложения кладутся в plan artifact (``auto_channels.proposed``), а PR
открывает отдельный workflow ``auto-channel.yml``; train для них PR не
пишет. Если meta-review на exact SHA ещё нет (kind=none; cached reject
сюда не относится), train в apply-фазе сам диспатчит его (manual-channel,
лимит ``AUTO_REVIEW_DISPATCH_LIMIT`` за цикл) — оператор для этого не
нужен; proposal канала появится следующим циклом при approve.

Superseded-канал (дрейф ``allowed_paths`` существующего канала): если у PR
уже есть enabled-канал в манифесте, но его ``allowed_paths`` не совпадает с
live file-set PR (Files API), merger с exact-match ``check_path_policy``
никогда не сматчит старую запись.  Политика допускает вторую запись того же
PR с ДРУГИМ набором путей (W-DUP, ``channel_gen._duplicate_finding``); train
при тех же merge-гейтах (open/non-draft/base main/mergeable/native success,
meta-review approve на exact head) предлагает новый канал с суффикс-id
``<slug>-<pr>b`` (прецедент ``fah-core-366b``) и точными live-путями; старая
запись остаётся как audit (I6).  Proposal блокируется, если live-набор уже
покрыт каким-либо каналом в live main или открытой policy-PR.

Bootstrap policy-PR (``HARNESS_POLICY_PR_BOOTSTRAP=1``, default off):
auto-channel открывает policy-PR, но self-канал живёт только в ветке, а
main-манифест его не содержит -- обычная оценка каналов не строит для него
Decision, и цепочка meta-review/merger не стартует. Train (единственный,
у кого APP_TOKEN умеет actions: write) находит открытые policy-PR строгой
формы (ветка ``auto/channel/*``, автор -- settings bot, точный title),
читает policy из ветки на exact head и доставляет merger'у РОВНО ОДИН
workflow_dispatch на (policy-PR, head SHA) с ``policy_ref``=ветка. Все
merge-гейты остаются в merger'е: train ничего не мержит и статусов не
пишет. Дедуп -- DispatchRecord/run-name exact SHA, active run канала и
занятая lane; новый head начинает заново.

Никаких direct merge/force/самодельных check-run'ов: мутирующие операции --
``POST .../manual-dev-merge.yml/dispatches``, ``POST <repo>/actions/workflows/
<producer>/dispatches`` (только когда required producer-статуса нет) и
``POST <repo>/actions/runs/<id>/rerun-failed-jobs`` (только для retryable
native conclusion). За прогон на lane выполняется не больше dispatch'ей, чем
позволяет лимит ``HARNESS_MERGER_LANE_CONCURRENCY`` (default 1): producer и
merger одного канала взаимоисключающие, разные PR одной lane -- только при
лимите > 1, разные lane независимы.

Snap-приоритизация порядка готовых каналов: decision-слой
``scripts/snap_priority.py`` (decision-слой; после перехода core на Nemotron) может переставить ПОРЯДОК готовых
кандидатов (decisions с dispatch). Это только перестановка: множество
кандидатов сохраняется, а лимиты lane/dispatch и дедуп PR/head применяются к
его порядку независимо. Snap недоступен, ответ не прошёл пороги или
``HARNESS_SNAP_DECISIONS=0`` -- остаётся детерминированный порядок channel_id;
план всегда несёт audit ``snap`` (used/reason/order/expected).

Snap-классификация producer-сбоя: когда маркеры commit status'а не дают ни
retryable-, ни owner-класса, Snap (``models.snap`` из ``fah.config.yml``)
может уточнить класс как ВХОД в retry-политику. Его ответ виден в audit
``decisions[].producer.snap`` (used/reason/model/class/confidence) и в stderr.
Firm-маркеры Snap не переопределяет, owner-класс не становится retryable,
merge Snap не разрешает; недоступность/мусор -- прежний fail-closed unknown.

Два клиента (least privilege, App установки не хватает на reads):

* ``gh`` -- App-токен ``MANAGE_APP_ID``: ТОЛЬКО POST dispatch'ей. App имеет
  actions: write, но НЕ имеет checks/statuses (это доказал live
  permission-зонд), поэтому читать им нельзя;
* ``gh_read`` -- workflow ``GITHUB_TOKEN``: ВСЕ обычные GET'ы (PR/files/
  check-runs/commit statuses/workflow runs/artifacts/policy contents).
  Workflow запрашивает ровно contents/pull-requests/checks/statuses/actions:
  read;
* ``protection_gh`` -- read-only App-токен ``PROTECTION_TOKEN``
  (administration: read): ТОЛЬКО GET branch protection. Никаких других
  чтений и никогда POST.

Branch protection (administration) для ``GITHUB_TOKEN`` недоступна: 403
трактуется как раньше (R3) -- declared producer mapping или честный
fail-closed skip, а не выдуманные required statuses. Отдельный read-only
App-токен ``PROTECTION_TOKEN`` (administration: read) читает live protection,
когда он передан: administration есть только у установки App, поэтому без
этого токена required statuses честно неизвестны.
"""
from __future__ import annotations

import argparse
import base64
import errno
import binascii
import io
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Sequence

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))

import channel_gen as cg  # noqa: E402
import manual_dev_merge as mdm  # noqa: E402
import snap_priority  # noqa: E402
from fah_config import canonical_owner, canonical_repo, normalize_repo, same_repo  # noqa: E402
from gh import GitHub, GitHubError  # noqa: E402

OWNER = canonical_owner()
MANAGE_REPO = canonical_repo("manage")
DEFAULT_MANIFEST = ROOT / "manual-dev-channels.yml"

MERGER_WORKFLOW_FILE = "manual-dev-merge.yml"
MERGER_WORKFLOW_NAME = "manage / manual-dev-merge"
# Частый heartbeat-триггер того же workflow: завершение любого ci-run'а
# (PR/push) просто будит цикл, потому что GitHub коалесцирует schedule.
# Это не merger: artifact завершившегося run'а train не читает и SHA не
# исключает.
CI_WORKFLOW_FILE = "ci.yml"
CI_WORKFLOW_NAME = "ci"
# run-name merger'а: `manual-dev-merge <lane> <channel_id> <sha>`.
# Lane виден в runs API без result-artifact, поэтому планировщик строит карту
# занятости полос по именам runs, не дожидаясь их завершения.
MERGER_RUN_NAME_PREFIX = "manual-dev-merge"
# Merger всегда диспатчится с default branch: его workflow/скрипт -- trusted
# код из main, а policy-ветка передаётся только input'ом policy_ref (данные).
MERGER_WORKFLOW_REF = "main"
TRAIN_WORKFLOW_FILE = "merge-train.yml"
TRAIN_WORKFLOW_NAME = "manage / merge-train"
POLICY_FILE = "manual-dev-channels.yml"
RESULT_ARTIFACT = "manual-dev-merge-result"
# repository_dispatch event_type, которым trusted producer сигнализирует о
# завершении своего прогона (wake train'а). Payload -- только advisory
# координаты: train валидирует форму и включает apply, но решения о dispatch
# заново выводит из API-чтений под обычными гейтами.
PRODUCER_COMPLETE_ACTION = "producer-complete"

# Commit-status contexts, которые ставит trusted producer, а не native CI.
# Только они участвуют в producer-гейте; native check runs (test/verify/...)
# проверяет сам merger.
PRODUCER_STATUS_NAMES = frozenset({"harness/verify", "external/verify"})

# Login trusted merger bot'а (App ``free-autonomy-harness-settings``), которым
# merge-train диспатчит ``manual-dev-merge``. Синхронизирован с actor-гейтом
# самого merger'а (#81): bot допускается наравне с ручным ``HARNESS_OPERATOR``.
MERGER_BOT_ACTOR = "free-autonomy-harness-settings[bot]"

ACTIVE_STATUSES = frozenset(
    {"queued", "in_progress", "waiting", "pending", "requested"}
)
# Сколько unavailable meta-review check run'ов ПОДРЯД после последнего
# успешного meta-review на exact SHA допустимо, прежде чем train перестаёт
# повторять dispatch. Merger внутри одного run'а делает ровно один повтор
# после unavailable; два unavailable run'а означают, что этот лимит уже
# исчерпан, и новый dispatch ничего не изменит.
#
# Счётчик не «навсегда»: он считается по check run'ам exact SHA, поэтому
# новый head SHA начинает с нуля, а свежий success на том же SHA
# (recovery-proof -- reviewer снова отвечает) сбрасывает unavailable-streak.
# Cached reject счётчик не сбрасывает: reject не ретраится вообще.
# Лимит -- декларативная конфигурация (env HARNESS_MAX_UNAVAILABLE_RETRIES,
# workflow передаёт repository variable), default 2 -- прежнее поведение.
UNAVAILABLE_RETRIES_ENV = "HARNESS_MAX_UNAVAILABLE_RETRIES"
DEFAULT_MAX_UNAVAILABLE_RETRIES = 2
MAX_RUN_PAGES = 10
DEFAULT_RUN_HISTORY = 30
DEFAULT_WAIT_TIMEOUT = 1800.0
DEFAULT_POLL_INTERVAL = 15.0

# Лимит одновременных dispatch'ей merger'а на одну lane (= repository канала).
# Это декларативная конфигурация, а не константа поведения: значение читается
# из env HARNESS_MERGER_LANE_CONCURRENCY (workflow передаёт repository
# variable). Default 1 -- прежнее поведение: одна lane, один dispatch за цикл.
# При 2 второй PR того же repository встаёт в очередь полосы, пока первый run
# ещё active: concurrency group merger'а с cancel-in-progress: false выполняет
# runs полосы последовательно и не отменяет их.
LANE_CONCURRENCY_ENV = "HARNESS_MERGER_LANE_CONCURRENCY"
DEFAULT_LANE_CONCURRENCY = 1

# Ограниченный self-retry цикла train'а. GitHub коалесцирует/задерживает
# частые schedule-запуски (факт: cron */15 реально отдавался раз в ~5 часов),
# а event-триггер у train'а только один -- завершение merger'а. После
# skip-only цикла цепочка засыпает: без active merger'а новых событий нет,
# и очередь стоит до следующего (непредсказуемого) тика. Поэтому пока есть
# канал в НЕ терминальном состоянии, train вместо выхода ждёт interval
# секунд и переоценивает только такие каналы, пока не истечёт budget.
# Любой реальный event отменяет ожидание (concurrency cancel-in-progress),
# поэтому ожидание никогда не блокирует очередь: оно лишь продлевает
# цепочку, когда событий нет. Это не «ещё чаще cron»: расписание не
# трогается, повтор идёт внутри уже запущенного прогона.
RETRY_BUDGET_ENV = "HARNESS_TRAIN_RETRY_BUDGET_SECONDS"
DEFAULT_RETRY_BUDGET_SECONDS = 900.0
RETRY_INTERVAL_ENV = "HARNESS_TRAIN_RETRY_INTERVAL_SECONDS"
DEFAULT_RETRY_INTERVAL_SECONDS = 120.0
# Жёсткий кап раундов: защита от замороженных часов/нулевого sleep в тестах.
# При штатных budget/interval раундов не больше budget/interval.
MAX_RETRY_ROUNDS = 100
# Жёсткий бюджет ВСЕГО цикла train'а (первичная оценка каналов + self-retry),
# от старта run_train до emit: job timeout-minutes: 30 (1800 c), поэтому
# default 1200 c оставляет ~10 мин запаса на checkout/pip/токены/upload.
# Дедлайн проверяется внутри циклов оценки и перед каждым sleep: исчерпание
# бюджета не отменяет уже принятые решения и не ослабляет гейты -- оставшиеся
# каналы пропускаются как deferred и будут оценены следующим тиком.
CYCLE_BUDGET_ENV = "HARNESS_TRAIN_CYCLE_BUDGET_SECONDS"
DEFAULT_CYCLE_BUDGET_SECONDS = 1200.0
# Фильтр терминальных каналов по списку открытых PR включается только на
# большом манифесте (в проде сотни enabled-каналов, большинство -- старые
# merged/closed PR). На малых манифестах (тесты/ручной запуск) лишних
# запросов нет: каждый канал оценивается как раньше.
OPEN_PR_FILTER_MIN_CHANNELS = 16

# ------------------------------------------------ retry policy (T133(3) PR-M1)
# Единая декларативная политика повторов merge-train. Значения -- только
# имена и дефолты: fah.config.yml (top-level ``merge.retry``) описывает
# дефолты, merge-train.yml передаёт repository variables, которые их
# переопределяют. Секретов здесь нет и быть не может.
#
# Пустое значение -- штатный дефолт; мусор/отрицательное число не роняют
# train: действует дефолт + warning в stderr (fail-closed гейты -- cached
# reject, native failure, PR merged/closed -- от этого не ослабляются).
#
# Счётчик попыток -- per (channel, pr, exact head SHA, stage) и живёт в
# DispatchRecord (result-artifact merger'а), поэтому переживает тики train:
# история runs перечитывается каждый прогон, памяти между прогонами нет.
MERGER_ATTEMPTS_ENV = "HARNESS_MAX_MERGER_ATTEMPTS"
PRE_REVIEW_RETRIES_ENV = "HARNESS_MAX_PRE_REVIEW_RETRIES"
MERGE_FAILURE_RETRIES_ENV = "HARNESS_MAX_MERGE_FAILURE_RETRIES"
NATIVE_RERUNS_ENV = "HARNESS_MAX_NATIVE_RERUNS"
NATIVE_RETRYABLE_CONCLUSIONS_ENV = "HARNESS_NATIVE_RETRYABLE_CONCLUSIONS"
PRODUCER_ATTEMPTS_ENV = "HARNESS_MAX_PRODUCER_ATTEMPTS"
PRODUCER_ATTEMPTS_COOLDOWN_ENV = "HARNESS_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES"
PRODUCER_PENDING_TTL_ENV = "HARNESS_PRODUCER_PENDING_TTL_MINUTES"
PRODUCER_DISPATCH_LIMIT_ENV = "HARNESS_PRODUCER_DISPATCH_LIMIT"
RETRY_BACKOFF_ENV = "HARNESS_RETRY_BACKOFF_SECONDS"
TRAIN_WAIT_AFTER_DISPATCH_ENV = "HARNESS_TRAIN_WAIT_AFTER_DISPATCH"

# Review-fix ledger-гейт (гонка 26.12): review-fix прогон живёт в fah-work
# дольше, чем train-тик, и целевой auto-channel PR мог быть пересобран и
# смержен, пока прогон шёл. Ledger-комментарий ведёт fah-core
# (scripts/dispatch.py: handle_review_fix, маркер <!-- harness-review-fix v1 -->,
# состояния dispatching/launched/failed/done). Train читает его read-only и
# откладывает merge/dispatch, пока прогон на этом head ещё активен: merge на
# устаревающий head убивает 26-минутный прогон впустую. Все имена/пороги --
# конфиг (fah.config.yml: review_fix), не константы в коде.
REVIEW_FIX_MARKER_ENV = "HARNESS_REVIEW_FIX_MARKER"
REVIEW_FIX_ACTIVE_STATES_ENV = "HARNESS_REVIEW_FIX_ACTIVE_STATES"
REVIEW_FIX_DONE_STATES_ENV = "HARNESS_REVIEW_FIX_DONE_STATES"
REVIEW_FIX_ACTIVE_TTL_ENV = "HARNESS_REVIEW_FIX_ACTIVE_TTL_MINUTES"
REVIEW_FIX_REBUILD_FRESH_ENV = "HARNESS_REVIEW_FIX_REBUILD_FRESH_MINUTES"

DEFAULT_REVIEW_FIX_MARKER = "<!-- harness-review-fix v1 -->"
DEFAULT_REVIEW_FIX_ACTIVE_STATES = ("dispatching", "launched")
# done -- легаси-имя завершённого прогона; completed/success -- настоящие.
DEFAULT_REVIEW_FIX_DONE_STATES = ("completed", "success", "failure", "done")
# TTL launched-записи: потерянный done не должен запирать merge навсегда.
DEFAULT_REVIEW_FIX_ACTIVE_TTL_MINUTES = 45.0
# Окно свежести rebuild-коммита для гейта review-fix-диспатча.
DEFAULT_REVIEW_FIX_REBUILD_FRESH_MINUTES = 10.0
# Максимальный cap TTL (минут): конфиг может сдвинуть TTL только вниз/в
# разумный верх, бесконечное запирание очереди через конфиг запрещён.
MAX_REVIEW_FIX_ACTIVE_TTL_MINUTES = 24 * 60.0
MAX_REVIEW_FIX_REBUILD_FRESH_MINUTES = 24 * 60.0
# Штатный возраст записи с пустым/битым at -- за TTL не считается
# «потерянным done» и держит fail-closed гейт.
REVIEW_FIX_MAX_AT_LENGTH = 32

DEFAULT_MAX_MERGER_ATTEMPTS = 2
DEFAULT_MAX_PRE_REVIEW_RETRIES = 2
DEFAULT_MAX_MERGE_FAILURE_RETRIES = 1
DEFAULT_MAX_NATIVE_RERUNS = 1
DEFAULT_NATIVE_RETRYABLE_CONCLUSIONS = (
    "cancelled",
    "timed_out",
    "startup_failure",
)
DEFAULT_MAX_PRODUCER_ATTEMPTS = 2
# Исчерпанный на одном head бюджет producer-попыток -- НЕ терминальная
# смерть: канал откладывается (deferred, non-terminal) и пересматривается
# после cooldown или нового head SHA. Минимум 1 минута -- защита от
# tight-loop на одном head, даже если конфиг пытается выставить 0.
DEFAULT_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES = 60.0
DEFAULT_PRODUCER_PENDING_TTL_MINUTES = 30.0
DEFAULT_PRODUCER_DISPATCH_LIMIT = 1
DEFAULT_RETRY_BACKOFF_SECONDS = 60.0
DEFAULT_TRAIN_WAIT_AFTER_DISPATCH = False
MAX_RETRY_BACKOFF_SECONDS = 300.0

# Stage счётчика попыток (четвёртый ключ кортежа).
STAGE_META_REVIEW = "meta_review"
STAGE_PRE_REVIEW = "pre_review"
STAGE_MERGE_FAILURE = "merge_failure"
STAGE_NATIVE = "native"
STAGE_PRODUCER = "producer"

CONFIG_PATH = ROOT / "fah.config.yml"
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})
# Матрица PR-M1: rerun разрешён ТОЛЬКО для этих conclusion'ов. failure и
# success через env включить нельзя: failure детерминирован (нужен фикс), а
# success не нуждается в повторе. Неизвестное/небезопасное значение
# отбрасывается с warning, а не расширяет rerun.
NATIVE_RERUNNABLE_CONCLUSIONS = frozenset(
    {"cancelled", "timed_out", "startup_failure"}
)

# Default branch: единственный ref, с которого разрешён ручной
# workflow_dispatch train'а, и единственный ref для dispatch'а merger'а.
# Dispatch с любой другой ветки/tag исполняет workflow и скрипт из этого ref'а
# с секретами и App-токеном, поэтому такой запуск запрещён
# (см. enforce_dispatch_ref и dispatch_ref).
DEFAULT_BRANCH = "main"
DEFAULT_BRANCH_REF = f"refs/heads/{DEFAULT_BRANCH}"


class MergeTrainError(RuntimeError):
    """Fail-closed ошибка конфигурации/состояния train'а."""


def merger_lane_concurrency(env: Mapping[str, str] | None = None) -> int:
    """Лимит одновременных merger-dispatch'ей на lane из env (default 1).

    Пустое значение -- штатный default (переменная не задана). Мусор, 0 и
    отрицательное число не роняют train: безопасный default 1 + warning в
    stderr, чтобы ошибка конфигурации была видна в логе, а не тихо меняла
    поведение.
    """
    source = os.environ if env is None else env
    raw = str(source.get(LANE_CONCURRENCY_ENV) or "").strip()
    if not raw:
        return DEFAULT_LANE_CONCURRENCY
    try:
        value = int(raw, 10)
    except ValueError:
        value = 0
    if value < 1:
        print(
            f"merge_train: WARNING {LANE_CONCURRENCY_ENV}={raw!r} "
            "некорректен (нужно целое число >= 1) — используется "
            f"default {DEFAULT_LANE_CONCURRENCY}",
            file=sys.stderr,
        )
        return DEFAULT_LANE_CONCURRENCY
    return value


def max_unavailable_retries(env: Mapping[str, str] | None = None) -> int:
    """LEGACY: cap повторов meta-review = ``max_merger_attempts`` (PR-M1).

    Прежнее имя env остаётся alias'ом; счёт теперь по merger-попыткам, а не
    по check run'ам (один merger run = 2 unavailable check run'а, из-за чего
    прежний cap default 2 делал повтор недостижимым).
    """
    return retry_policy(env).max_merger_attempts


def retry_budget_seconds(env: Mapping[str, str] | None = None) -> float:
    """Бюджет ожидания self-retry в секундах (default 900; 0 = выключено).

    Пустое значение -- штатный default. ``0`` выключает повтор: прежнее
    поведение «один цикл и выход». Мусор и отрицательное число не роняют
    train: безопасный default + warning в stderr.
    """
    source = os.environ if env is None else env
    raw = str(source.get(RETRY_BUDGET_ENV) or "").strip()
    if not raw:
        return DEFAULT_RETRY_BUDGET_SECONDS
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if value < 0:
        print(
            f"merge_train: WARNING {RETRY_BUDGET_ENV}={raw!r} "
            "некорректен (нужно число >= 0) — используется "
            f"default {DEFAULT_RETRY_BUDGET_SECONDS:.0f}",
            file=sys.stderr,
        )
        return DEFAULT_RETRY_BUDGET_SECONDS
    return value


def retry_interval_seconds(env: Mapping[str, str] | None = None) -> float:
    """Пауза между раундами self-retry (default 120 c, должна быть > 0)."""
    source = os.environ if env is None else env
    raw = str(source.get(RETRY_INTERVAL_ENV) or "").strip()
    if not raw:
        return DEFAULT_RETRY_INTERVAL_SECONDS
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if value <= 0:
        print(
            f"merge_train: WARNING {RETRY_INTERVAL_ENV}={raw!r} "
            "некорректен (нужно число > 0) — используется "
            f"default {DEFAULT_RETRY_INTERVAL_SECONDS:.0f}",
            file=sys.stderr,
        )
        return DEFAULT_RETRY_INTERVAL_SECONDS
    return value


def cycle_budget_seconds(env: Mapping[str, str] | None = None) -> float:
    """Бюджет всего цикла train'а (оценка + self-retry), default 1200 c.

    Должен быть с запасом меньше job timeout-minutes: 30 (1800 c). ``0``
    выключает бюджет (тесты/ручной разбор); мусор/отрицательное -> default.
    """
    source = os.environ if env is None else env
    raw = str(source.get(CYCLE_BUDGET_ENV) or "").strip()
    if not raw:
        return DEFAULT_CYCLE_BUDGET_SECONDS
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if value != value or value < 0:
        print(
            f"merge_train: WARNING {CYCLE_BUDGET_ENV}={raw!r} "
            "некорректен (нужно число >= 0) — используется "
            f"default {DEFAULT_CYCLE_BUDGET_SECONDS:.0f}",
            file=sys.stderr,
        )
        return DEFAULT_CYCLE_BUDGET_SECONDS
    return value


@dataclass(frozen=True)
class RetryPolicy:
    """Декларативные cap'ы/backoff повторов merge-train (PR-M1, T133(3)).

    Все поля читаются из ``fah.config.yml`` (``merge.retry``: имена env ->
    дефолты) и переопределяются одноимёнными env/repository variables.
    ``0`` у cap'а -- валидная политика «не повторять»; мусор не принимается:
    действует дефолт с warning, train не падает.
    """

    max_merger_attempts: int = DEFAULT_MAX_MERGER_ATTEMPTS
    max_pre_review_retries: int = DEFAULT_MAX_PRE_REVIEW_RETRIES
    max_merge_failure_retries: int = DEFAULT_MAX_MERGE_FAILURE_RETRIES
    max_native_reruns: int = DEFAULT_MAX_NATIVE_RERUNS
    native_retryable_conclusions: tuple[str, ...] = (
        DEFAULT_NATIVE_RETRYABLE_CONCLUSIONS
    )
    max_producer_attempts: int = DEFAULT_MAX_PRODUCER_ATTEMPTS
    producer_attempts_cooldown_minutes: float = (
        DEFAULT_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES
    )
    producer_pending_ttl_minutes: float = DEFAULT_PRODUCER_PENDING_TTL_MINUTES
    producer_dispatch_limit: int = DEFAULT_PRODUCER_DISPATCH_LIMIT
    retry_backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS
    train_wait_after_dispatch: bool = DEFAULT_TRAIN_WAIT_AFTER_DISPATCH

    def backoff_for(self, attempt: int) -> float:
        """Экспонента с капом (60, 120, 240, 300): без tight-retry-цикла."""
        exponent = max(0, min(int(attempt) - 1, 8))
        return min(
            self.retry_backoff_seconds * (2**exponent),
            MAX_RETRY_BACKOFF_SECONDS,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "max_merger_attempts": self.max_merger_attempts,
            "max_pre_review_retries": self.max_pre_review_retries,
            "max_merge_failure_retries": self.max_merge_failure_retries,
            "max_native_reruns": self.max_native_reruns,
            "native_retryable_conclusions": list(
                self.native_retryable_conclusions
            ),
            "max_producer_attempts": self.max_producer_attempts,
            "producer_attempts_cooldown_minutes": (
                self.producer_attempts_cooldown_minutes
            ),
            "producer_pending_ttl_minutes": self.producer_pending_ttl_minutes,
            "producer_dispatch_limit": self.producer_dispatch_limit,
            "retry_backoff_seconds": self.retry_backoff_seconds,
            "train_wait_after_dispatch": self.train_wait_after_dispatch,
        }


def _read_config_text(path: Path) -> str:
    """fah.config.yml с лимитом байт; symlink-follow допустим (локальный
    доверенный конфиг), превышение — OSError до парсинга."""
    with path.open("rb") as fh:
        raw = fh.read(MAX_CONFIG_FILE_BYTES + 1)
    if len(raw) > MAX_CONFIG_FILE_BYTES:
        raise OSError(
            errno.EFBIG,
            f"config too large (> {MAX_CONFIG_FILE_BYTES} bytes; fail-closed): {path}",
        )
    return raw.decode("utf-8")


def _config_retry_defaults(
    path: str | Path | None = None,
) -> dict[str, Any]:
    """``merge.retry`` из fah.config.yml; нет файла/секции -- пусто.

    Конфиг несёт только имена и дефолты (значений секретов там нет по
    контракту). Ошибка чтения не роняет train: встроенные дефолты остаются.
    """
    config_path = CONFIG_PATH if path is None else Path(path)
    try:
        doc = yaml.safe_load(_read_config_text(config_path))
    except FileNotFoundError:
        # Нет файла -- штатно: действуют встроенные дефолты (как у
        # decision_model для models).
        return {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
        print(
            f"merge_train: WARNING {config_path}: {exc} -- retry policy "
            "использует встроенные дефолты",
            file=sys.stderr,
        )
        return {}
    merge = doc.get("merge") if isinstance(doc, dict) else None
    retry = merge.get("retry") if isinstance(merge, dict) else None
    return dict(retry) if isinstance(retry, dict) else {}


def _setting_raw(
    source: Mapping[str, str], config: Mapping[str, Any], name: str
) -> Any:
    """env важнее config-дефолта; пустая строка = «не задано»."""
    raw = source.get(name)
    if raw is None or str(raw).strip() == "":
        raw = config.get(name)
    if raw is None or str(raw).strip() == "":
        return None
    return raw


def _warn_setting(name: str, raw: Any, expected: str, default: Any) -> None:
    print(
        f"merge_train: WARNING {name}={raw!r} некорректен ({expected}) -- "
        f"используется default {default}",
        file=sys.stderr,
    )


def _int_setting(
    source: Mapping[str, str],
    config: Mapping[str, Any],
    name: str,
    default: int,
    *,
    minimum: int = 0,
) -> int:
    raw = _setting_raw(source, config, name)
    if raw is None:
        return default
    try:
        value = int(str(raw).strip(), 10)
    except ValueError:
        value = minimum - 1
    if value < minimum:
        _warn_setting(name, raw, f"нужно целое число >= {minimum}", default)
        return default
    return value


def _float_setting(
    source: Mapping[str, str],
    config: Mapping[str, Any],
    name: str,
    default: float,
    *,
    minimum: float = 0.0,
) -> float:
    raw = _setting_raw(source, config, name)
    if raw is None:
        return default
    try:
        value = float(str(raw).strip())
    except ValueError:
        value = -1.0
    if value != value or value == float("inf") or value < minimum:
        _warn_setting(name, raw, f"нужно число >= {minimum}", default)
        return default
    return value


def _conclusions_setting(
    source: Mapping[str, str], config: Mapping[str, Any]
) -> tuple[str, ...]:
    """Rerun-список conclusion'ов: только безопасный набор из матрицы.

    failure/success и прочие значения игнорируются с warning: rerun
    детерминированного провала или успешного check'а запрещён независимо от
    конфигурации. Пустой после фильтра список = дефолт.
    """
    raw = _setting_raw(source, config, NATIVE_RETRYABLE_CONCLUSIONS_ENV)
    if raw is None:
        return DEFAULT_NATIVE_RETRYABLE_CONCLUSIONS
    items = raw if isinstance(raw, (list, tuple)) else str(raw).split(",")
    cleaned = tuple(
        dict.fromkeys(
            str(item).strip().lower() for item in items if str(item).strip()
        )
    )
    allowed = tuple(
        item for item in cleaned if item in NATIVE_RERUNNABLE_CONCLUSIONS
    )
    rejected = [item for item in cleaned if item not in NATIVE_RERUNNABLE_CONCLUSIONS]
    if rejected:
        _warn_setting(
            NATIVE_RETRYABLE_CONCLUSIONS_ENV,
            raw,
            "только " + ", ".join(sorted(NATIVE_RERUNNABLE_CONCLUSIONS)),
            ",".join(allowed or DEFAULT_NATIVE_RETRYABLE_CONCLUSIONS),
        )
    return allowed or DEFAULT_NATIVE_RETRYABLE_CONCLUSIONS


def _bool_setting(
    source: Mapping[str, str],
    config: Mapping[str, Any],
    name: str,
    default: bool,
) -> bool:
    raw = _setting_raw(source, config, name)
    if raw is None:
        return default
    text = str(raw).strip().lower()
    if text in _TRUE_VALUES:
        return True
    if text in _FALSE_VALUES:
        return False
    _warn_setting(name, raw, "1/true/yes/on или 0/false/no/off", default)
    return default


def retry_policy(
    env: Mapping[str, str] | None = None,
    *,
    config_path: str | Path | None = None,
) -> RetryPolicy:
    """RetryPolicy: fah.config.yml дефолты -> env override -> валидация.

    ``HARNESS_MAX_MERGER_ATTEMPTS`` -- общий cap merger-dispatch'ей на
    (channel, pr, SHA); легаси-имя ``HARNESS_MAX_UNAVAILABLE_RETRIES``
    читается как alias, пока новое не задано (прежние деплойменты не ломаются).
    """
    source: Mapping[str, str] = os.environ if env is None else env
    config = _config_retry_defaults(config_path)
    if str(source.get(MERGER_ATTEMPTS_ENV) or "").strip():
        attempts = _int_setting(
            source, config, MERGER_ATTEMPTS_ENV, DEFAULT_MAX_MERGER_ATTEMPTS
        )
    elif str(source.get(UNAVAILABLE_RETRIES_ENV) or "").strip():
        attempts = _int_setting(
            source,
            config,
            UNAVAILABLE_RETRIES_ENV,
            DEFAULT_MAX_MERGER_ATTEMPTS,
        )
    else:
        attempts = _int_setting(
            source, config, MERGER_ATTEMPTS_ENV, DEFAULT_MAX_MERGER_ATTEMPTS
        )
    return RetryPolicy(
        max_merger_attempts=attempts,
        max_pre_review_retries=_int_setting(
            source,
            config,
            PRE_REVIEW_RETRIES_ENV,
            DEFAULT_MAX_PRE_REVIEW_RETRIES,
        ),
        max_merge_failure_retries=_int_setting(
            source,
            config,
            MERGE_FAILURE_RETRIES_ENV,
            DEFAULT_MAX_MERGE_FAILURE_RETRIES,
        ),
        max_native_reruns=_int_setting(
            source, config, NATIVE_RERUNS_ENV, DEFAULT_MAX_NATIVE_RERUNS
        ),
        native_retryable_conclusions=_conclusions_setting(source, config),
        max_producer_attempts=_int_setting(
            source,
            config,
            PRODUCER_ATTEMPTS_ENV,
            DEFAULT_MAX_PRODUCER_ATTEMPTS,
        ),
        producer_attempts_cooldown_minutes=_float_setting(
            source,
            config,
            PRODUCER_ATTEMPTS_COOLDOWN_ENV,
            DEFAULT_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES,
            minimum=1.0,
        ),
        producer_pending_ttl_minutes=_float_setting(
            source,
            config,
            PRODUCER_PENDING_TTL_ENV,
            DEFAULT_PRODUCER_PENDING_TTL_MINUTES,
        ),
        producer_dispatch_limit=_int_setting(
            source,
            config,
            PRODUCER_DISPATCH_LIMIT_ENV,
            DEFAULT_PRODUCER_DISPATCH_LIMIT,
            minimum=1,
        ),
        retry_backoff_seconds=min(
            _float_setting(
                source,
                config,
                RETRY_BACKOFF_ENV,
                DEFAULT_RETRY_BACKOFF_SECONDS,
            ),
            MAX_RETRY_BACKOFF_SECONDS,
        ),
        train_wait_after_dispatch=_bool_setting(
            source,
            config,
            TRAIN_WAIT_AFTER_DISPATCH_ENV,
            DEFAULT_TRAIN_WAIT_AFTER_DISPATCH,
        ),
    )


def retry_after_seconds(error: BaseException) -> float | None:
    """Retry-After из ошибки клиента (если gh.py его отдал), иначе None."""
    raw = getattr(error, "retry_after", None)
    if raw is None:
        headers = getattr(error, "headers", None)
        if isinstance(headers, Mapping):
            raw = headers.get("Retry-After")
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return None
    try:
        value = float(str(raw).strip())
    except ValueError:
        return None
    if value != value or value < 0:
        return None
    return min(value, MAX_RETRY_BACKOFF_SECONDS)


def retry_delay_seconds(
    error: BaseException, retry: RetryPolicy, *, attempt: int = 1
) -> float:
    """Пауза перед повтором после 403/429: Retry-After или экспонента."""
    explicit = retry_after_seconds(error)
    if explicit is not None:
        return explicit
    return retry.backoff_for(attempt)


def is_rate_limit_error(error: BaseException) -> bool:
    """403 -- это rate limit (а не «нет прав»), 429 -- всегда.

    403 без признаков лимита остаётся прежним unreadable-skip: backoff
    бессмысленен, если токену действительно не хватает прав. Признаки:
    Retry-After (атрибут/заголовок, если клиент его отдал) или текст тела
    про rate limit/abuse.
    """
    if getattr(error, "status", None) == 429:
        return True
    if getattr(error, "status", None) != 403:
        return False
    if retry_after_seconds(error) is not None:
        return True
    body = str(getattr(error, "body", "") or "").casefold()
    return (
        "rate limit" in body
        or "secondary rate" in body
        or "abuse" in body
        or "retry-after" in body
    )


def log_retry_decision(
    *,
    channel_id: str,
    pr: int,
    head_sha: str,
    stage: str,
    attempt: int,
    cap: int,
    retry_class: str,
    action: str,
) -> None:
    """Audit-строка решения retry-политики (без секретов и текстов PR).

    Поля ровно по матрице PR-M1: channel, pr, sha, stage, attempt, cap,
    class, action. ``attempt`` -- сколько попыток уже зафиксировано для
    (channel, pr, sha, stage); dispatch означает попытку ``attempt + 1``.
    """
    print(
        "merge_train: decision "
        f"channel={channel_id} pr={pr} sha={head_sha[:12] or 'missing'} "
        f"stage={stage} attempt={attempt} cap={cap} "
        f"class={retry_class or 'none'} action={action}",
        file=sys.stderr,
    )


# ------------------------------------------------------------------- policy
def load_channels(path: Path) -> dict[str, mdm.ChannelPolicy]:
    """Строгая frozen policy; train работает только с enabled каналами."""
    policies = mdm.load_policy(path)
    return {cid: p for cid, p in policies.items() if p.enabled}


def is_self_channel(policy: mdm.ChannelPolicy) -> bool:
    """Self-канал policy-PR: меняет manual-dev-channels.yml в этом же репо."""
    return (
        same_repo(policy.repository, MANAGE_REPO)
        and policy.allowed_paths is not None
        and POLICY_FILE in policy.allowed_paths
    )


def dispatch_ref(policy: mdm.ChannelPolicy) -> str:
    """Ref для workflow_dispatch merger'а: ВСЕГДА default branch (main).

    Dispatch с ветки PR исполнял бы workflow-файл и checkout этой ветки с
    секретами и App-токеном: ветка могла подменить шаги и забрать приватный
    ключ App'а или выполнить произвольную мутацию. Поэтому branch-ref не
    используется ни для одного канала, включая self-канал policy-PR.

    Merger читает policy из main. Self-канал, которого в main ещё нет, не
    диспатчится вовсе (см. ``self_channel_policy_drift``): провести его
    запись в trusted merger сможет только policy_ref-механизм
    (fah-manage-settings#86).
    """
    return DEFAULT_BRANCH


def merger_policy_ref(policy: mdm.ChannelPolicy) -> str:
    """Ref, откуда merger читает manual-dev-channels.yml как данные.

    Self-канал policy-PR: его запись может существовать только в ветке PR,
    поэтому policy_ref = ``head_ref`` (merger сверит запись с main).
    Обычный канал: только main.
    """
    if is_self_channel(policy):
        return policy.head_ref
    return MERGER_WORKFLOW_REF


def operator_gate_compatible(operator: str, dispatch_actor: str) -> bool:
    """Пропустит ли operator gate merger'а dispatch от этого actor'а.

    Merger разрешает ровно два случая (#81): trusted bot ``MERGER_BOT_ACTOR``
    (merge-train) и ручной ``HARNESS_OPERATOR``. Bot проверяется ПЕРВЫМ и
    пропускается до сверки с оператором, поэтому штатный кейс
    ``HARNESS_OPERATOR=beassaf01`` (человек) + dispatch от App
    ``free-autonomy-harness-settings`` (``dispatch_actor =
    "free-autonomy-harness-settings[bot]"``) совместим именно через
    bot-ветку; значение оператора в этом кейсе роли не играет (в т.ч.
    пустое).

    ``dispatch_actor`` обязан быть реальным login'ом App'а
    (``<app-slug>[bot]`` из create-github-app-token), а не ``github.actor``
    или статичной догадкой. Пустой actor не совместим ни с чем: это значит,
    что workflow его не передал, и merger гарантированно упадёт на gate.
    """
    if not dispatch_actor:
        return False
    if dispatch_actor == MERGER_BOT_ACTOR:
        return True
    return bool(operator) and operator == dispatch_actor


# ---------------------------------------------------------------- TOCTOU
def _policy_entry(
    gh_read: Any, policy: mdm.ChannelPolicy, ref: str
) -> mdm.ChannelPolicy | None:
    """Policy-запись канала из документа по ``ref``; None = канала там нет.

    ``ref`` -- exact commit SHA или имя ветки: для ветки PR читается exact head
    SHA (не подвижный head_ref), для main -- сам main. Документ -- только
    данные: YAML парсится strict-валидатором канала и никогда не исполняется.
    """
    entry = _policy_document(gh_read, policy.repository, ref).get(
        policy.channel_id
    )
    if entry is None:
        return None
    return mdm._validate_channel(policy.channel_id, entry)


def _policy_document(
    gh_read: Any, repository: str, ref: str
) -> dict[str, Any]:
    """Сырое ``channels`` mapping policy-документа на ``ref``.

    Общий read-only слой для self-каналов: ``ref`` -- exact commit SHA или
    ветка, содержимое -- только данные (YAML), никогда не исполняется.
    Ошибки чтения/декодирования пробрасываются как MergeTrainError.
    """
    quoted = urllib.parse.quote(ref, safe="")
    data = gh_read.get(
        f"/repos/{repository}/contents/{POLICY_FILE}?ref={quoted}"
    )
    if not isinstance(data, dict):
        raise MergeTrainError("GitHub вернул неожиданный payload contents")
    encoding = str(data.get("encoding") or "")
    content = str(data.get("content") or "")
    if encoding != "base64" or not content:
        raise MergeTrainError(
            f"contents API без base64 content (encoding={encoding or 'missing'})"
        )
    try:
        # GitHub отдаёт base64 с переводами строк (каждые ~60 символов):
        # validate=True их отвергает, поэтому whitespace снимается явно,
        # а прочие не-алфавитные символы по-прежнему fail-closed.
        compact = "".join(content.split())
        raw = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise MergeTrainError(f"contents API: невалидный base64: {exc}") from exc
    if len(raw) > mdm.MAX_POLICY_FILE_BYTES:
        raise MergeTrainError(
            f"policy blob too large ({len(raw)} > {mdm.MAX_POLICY_FILE_BYTES} "
            "bytes; fail-closed)"
        )
    try:
        doc = yaml.safe_load(raw)
    except (yaml.YAMLError, RecursionError) as exc:
        raise MergeTrainError(f"policy не YAML: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("channels"), dict):
        raise MergeTrainError("policy не содержит channels mapping")
    return doc["channels"]


# Единственный источник истины -- merger: локальная копия списка полей молча
# разошлась бы с его сверкой при добавлении поля.
_POLICY_COMPARED_FIELDS = mdm._POLICY_COMPARED_FIELDS


def _policy_document_divergence(
    gh_read: Any,
    main_document: Mapping[str, Any],
    branch_document: Mapping[str, Any],
    *,
    policy_ref: str,
    policy_ref_sha: str,
) -> list[str]:
    """Расхождения policy-ветки с main, которые merger отклонит (TOCTOU).

    Merger читает policy self-канала с exact SHA ветки и требует, чтобы
    КАЖДАЯ main-запись, существовавшая на merge-base ветки и main, была в
    ветке без изменений: пропавший канал или другое значение поля -- отказ
    «расходится с main». Канал, добавленный в main уже ПОСЛЕ ответвления
    ветки (отсутствует на merge-base), ветка не трогала -- merger его
    пропускает (audit #639 p.5); train зеркалит это через тот же
    ``mdm.policy_ref_merge_base``/``mdm._load_policy_blob_at_sha``. Merge-base
    и policy на нём читаются лениво и только если в ветке чего-то не хватает;
    любая ошибка чтения/сравнения -- fail-closed расхождение. Единственное
    исключение merger'а -- ``enabled: true→false`` для канала с мёртвым live
    PR; train повторяет и эту проверку через тот же ``_dead_pr_problem``
    (кэш на канал за вызов), иначе диспатчил бы заведомо красный run.

    Сверяются только main-записи. Каналы, существующие лишь в ветке
    (extra), merger разрешает условно: policy_ref обязан указывать ровно на
    head мерджащегося PR, и PR обязан менять policy-файл
    (``_extra_new_channel_problems``). Train уже гарантирует пин
    (``policy_ref`` = head_ref, читается по exact SHA), а проверку файлов PR
    оставляет merger'у -- дублировать её здесь незачем.

    Ветка -- снимок main на момент создания policy-PR: пока main движется,
    снимок устаревает, и dispatch гарантированно завершится отказом. Поэтому
    train сверяет документы до dispatch'а; lifecycle обновит ветку, новый
    head начнёт заново.
    """
    problems: list[str] = []
    dead_pr_cache: dict[tuple[str, int], str | None] = {}
    merge_base_policies: dict[str, mdm.ChannelPolicy] | None = None
    merge_base_error: str | None = None
    merge_base_resolved = False

    def resolve_merge_base() -> None:
        nonlocal merge_base_policies, merge_base_error, merge_base_resolved
        if merge_base_resolved:
            return
        merge_base_resolved = True
        try:
            raw_ref = str(policy_ref or "").strip()
            if not raw_ref:
                raise mdm.ManualDevMergeError("policy_ref пуст")
            ref = mdm.normalize_policy_ref(raw_ref)
            sha = str(policy_ref_sha or "").strip()
            if not mdm.SHA_RE.fullmatch(sha):
                raise mdm.ManualDevMergeError(
                    f"policy_ref {ref!r}: нет exact head SHA "
                    f"(got {sha or 'missing'!r})"
                )
            base_sha = mdm.policy_ref_merge_base(
                gh_read, ref, sha, repository=MANAGE_REPO
            )
            merge_base_policies = mdm._load_policy_blob_at_sha(
                gh_read,
                base_sha,
                repository=MANAGE_REPO,
                label=f"policy_ref {ref!r}@{sha} merge-base {base_sha}",
                source=f"{MANAGE_REPO}@{DEFAULT_BRANCH}@{base_sha}",
            )
        except Exception as exc:  # noqa: BLE001 — fail-closed, без исключений наружу
            merge_base_error = f"{type(exc).__name__}: {exc}"

    for channel_id, main_entry in main_document.items():
        branch_entry = branch_document.get(channel_id)
        if branch_entry is None:
            resolve_merge_base()
            if merge_base_error is not None:
                problems.append(
                    f"{channel_id}: отсутствует в policy ветки; merge-base "
                    f"не проверен (fail-closed): {merge_base_error}"
                )
                continue
            if (
                merge_base_policies is not None
                and str(channel_id) not in merge_base_policies
            ):
                # Канал добавлен в main после ответвления ветки: ветка его не
                # трогала, merger пропустит его так же (audit #639 p.5).
                continue
            problems.append(f"{channel_id}: отсутствует в policy ветки")
            continue
        try:
            main_policy = mdm._validate_channel(str(channel_id), main_entry)
            branch_policy = mdm._validate_channel(str(channel_id), branch_entry)
        except mdm.ManualDevMergeError as exc:
            problems.append(f"{channel_id}: запись невалидна: {exc}")
            continue
        diffs = [
            f"{name}: main={getattr(main_policy, name)!r} "
            f"branch={getattr(branch_policy, name)!r}"
            for name in _POLICY_COMPARED_FIELDS
            if getattr(main_policy, name) != getattr(branch_policy, name)
        ]
        if not diffs:
            continue
        if mdm._is_disable_transition(main_policy, branch_policy):
            # То же исключение, что у merger'а: отключить можно только канал
            # с мёртвым live PR. Живой PR остаётся расхождением.
            key = (main_policy.repository, main_policy.pr)
            if key not in dead_pr_cache:
                dead_pr_cache[key] = mdm._dead_pr_problem(gh_read, main_policy)
            dead_problem = dead_pr_cache[key]
            if dead_problem is None:
                continue
            diffs = diffs + [dead_problem]
        problems.append(f"{channel_id}: " + "; ".join(diffs))
    return problems


def self_channel_policy_drift(
    gh_read: Any, policy: mdm.ChannelPolicy, head_sha: str
) -> str:
    """Проверить self-канал перед dispatch'ем; пустая строка = можно.

    Merger диспатчится из main (``dispatch_ref``), но policy для self-канала
    читает с ветки через ``policy_ref``. Существующий ``channel_id``:
    запись ветки на exact head SHA обязана совпасть с live main-записью по
    всем полям (расширенный allowed_paths, ослабленные native checks, другой
    PR/head_ref -- отказ). Main читается в момент проверки, а не берётся из
    checkout: устаревший локальный main не эталон. НОВЫЙ self-канал (есть
    только в ветке) пропускается к merger'у: он читает ветку как данные
    policy_ref и сам проверяет строгую форму новой записи (repo/base/head_ref/
    pr/native/paths) и номер открытого PR на exact head SHA до мутаций.

    Дополнительно сверяется ВЕСЬ документ: merger отклонит policy_ref, если
    любой main-канал, существовавший на merge-base ветки, отсутствует в
    ветке или отличается от main-записи (канал, добавленный в main после
    ответвления, merger пропускает -- см. ``_policy_document_divergence``).
    Ветка -- снимок main на момент создания PR, поэтому устаревший снимок
    гарантирует красный run; dispatch в таком состоянии не делается.
    """
    try:
        branch_document = _policy_document(gh_read, policy.repository, head_sha)
    except (GitHubError, MergeTrainError) as exc:
        return f"self-channel: policy ветки не читается -- dispatch отменён: {exc}"
    branch_entry = branch_document.get(policy.channel_id)
    if branch_entry is None:
        return (
            f"self-channel: канал {policy.channel_id!r} отсутствует в policy "
            "ветки -- dispatch отменён"
        )
    try:
        main_document = _policy_document(
            gh_read, policy.repository, DEFAULT_BRANCH
        )
    except (GitHubError, MergeTrainError) as exc:
        return f"self-channel: policy main не читается -- dispatch отменён: {exc}"
    main_entry = main_document.get(policy.channel_id)
    if main_entry is not None:
        try:
            main_policy = mdm._validate_channel(policy.channel_id, main_entry)
            branch_policy = mdm._validate_channel(
                policy.channel_id, branch_entry
            )
        except mdm.ManualDevMergeError as exc:
            return (
                f"self-channel: policy: запись {policy.channel_id!r} "
                f"невалидна -- dispatch отменён: {exc}"
            )
        problems = []
        for name in _POLICY_COMPARED_FIELDS:
            # Эталон -- live main-entry, а не frozen policy из checkout: main
            # мог уехать между checkout и POST, и ветка, равная устаревшему
            # main, не должна проходить guard.
            main_value = getattr(main_policy, name)
            branch_value = getattr(branch_policy, name)
            if main_value != branch_value:
                problems.append(
                    f"{name} main={main_value!r} branch={branch_value!r}"
                )
        if problems:
            return (
                "self-channel policy drift: merger читал бы policy, отличную "
                "от main-записи -- dispatch отменён: " + "; ".join(problems)
            )
    divergence = _policy_document_divergence(
        gh_read,
        main_document,
        branch_document,
        policy_ref=policy.head_ref,
        policy_ref_sha=head_sha,
    )
    if divergence:
        shown = "; ".join(divergence[:10])
        if len(divergence) > 10:
            shown += f"; ... ещё {len(divergence) - 10}"
        return (
            "self-channel policy drift: ветка -- устаревший снимок main "
            "(merger отклонит policy_ref) -- dispatch отменён: " + shown
        )
    return ""


def pre_dispatch_recheck(
    gh_read: Any,
    policy: mdm.ChannelPolicy,
    decision: Decision,
    *,
    confirmed_unconfirmed: bool = False,
) -> str:
    """TOCTOU непосредственно перед POST; пустая строка = можно диспатчить.

    Повторно читает PR и требует exact head SHA из решения: между оценкой и
    dispatch ветку могли обновить. Для self-канала дополнительно сверяет
    policy-запись ветки с main-записью.

    ``confirmed_unconfirmed=True`` (только bootstrap policy-PR, у которого
    на выборе подтверждён open confirmed unconfirmed-issue в fah-core):
    лейбл ``harness:unconfirmed`` сам по себе не отменяет dispatch -- но
    подтверждение перепроверяется ЖИВЫМ чтением здесь же (fail-closed:
    нет/не читается/не confirmed -> отмена как раньше).
    """
    try:
        pr = mdm.get_pr(gh_read, policy)
    except (mdm.ManualDevMergeError, GitHubError) as exc:
        return f"TOCTOU recheck: PR недоступен -- dispatch отменён: {exc}"
    current_sha = str((pr.get("head") or {}).get("sha") or "")
    if current_sha != decision.head_sha:
        return (
            "TOCTOU recheck: head SHA изменился между оценкой и dispatch "
            f"({decision.head_sha[:12] or 'missing'} -> "
            f"{current_sha[:12] or 'missing'}) -- dispatch отменён"
        )
    if pr.get("merged") or pr.get("merged_at") or str(pr.get("state") or "") != "open":
        return (
            "TOCTOU recheck: PR больше не open/non-merged "
            f"(state={pr.get('state') or 'missing'}) -- dispatch отменён"
        )
    label = mdm.pr_unconfirmed_label(prefix="merge_train")
    labeled = mdm.pr_has_unconfirmed_label(pr, label)
    if labeled is None:
        return (
            "TOCTOU recheck: labels PR не распознаны -- dispatch отменён "
            "(fail-closed)"
        )
    if labeled:
        if not confirmed_unconfirmed:
            return (
                f"TOCTOU recheck: PR помечен {label} -- dispatch отменён "
                "(merge отложен до снятия)"
            )
        # Bootstrap + подтверждённый unconfirmed-issue: лейбл не отмена,
        # но подтверждение обязано быть живым на этот PR (не только на
        # выборе): confirmed-ишью ищется заново; нет/сбой -> отмена.
        number = int(getattr(policy, "pr", 0) or 0)
        still_confirmed, still_reason = _policy_pr_confirmed_issue(
            gh_read, number, current_sha
        )
        if not still_confirmed:
            return (
                f"TOCTOU recheck: PR помечен {label}, confirmed-ишью не "
                f"подтверждён заново ({still_reason}) -- dispatch отменён"
            )
    if is_self_channel(policy):
        drift = self_channel_policy_drift(gh_read, policy, decision.head_sha)
        if drift:
            return drift
    return ""


# ---------------------------------------------------------------- producers
@dataclass(frozen=True)
class ProducerSpec:
    """Как запустить trusted producer commit-status'ов для репозитория.

    ``produced_statuses`` -- контексты, которые ставит именно этот workflow
    (или его downstream), а не native CI. ``inputs`` получает номер PR и exact
    head SHA и возвращает workflow_dispatch inputs строками.
    """

    repository: str
    workflow: str
    ref: str
    produced_statuses: tuple[str, ...]
    inputs: Callable[[int, str], dict[str, str]]
    note: str = ""


def _fah_core_producer_inputs(pr: int, head_sha: str) -> dict[str, str]:
    return {"pr": str(pr), "head_sha": head_sha}


def _fah_verify_producer_inputs(pr: int, head_sha: str) -> dict[str, str]:
    # external / verify (verify.yml): ref-режим проверяет уже запушенный
    # commit по SHA; target_repo -- проверяемый репозиторий (self-verify
    # в PR использует target=core, target_repo=github.repository).
    del pr  # verify.yml не принимает номер PR
    return {
        "mode": "ref",
        "target": "core",
        "target_repo": canonical_repo("verify"),
        "head_sha": head_sha,
    }


# Live survey 2026-12-18 (workflow_dispatch + commit status producer):
#   * fah-core     -- core / verify-pr (verify-pr.yml) ставит harness/verify
#                     и запускает external/verify через fah-verify;
#   * fah-verify   -- external / verify (verify.yml) ставит только
#                     external/verify; workflow'а, который ставит
#                     harness/verify, в fah-verify нет;
#   * fah-work/fah-shell/fah-console/fah-connection/fah-manage-settings/
#     fah-docs/dev-oauth -- workflow_dispatch workflow'а, который
#     постит harness/verify, не найдено: mapping None, train это логирует
#     и не выдумывает producer.
PRODUCERS: dict[str, ProducerSpec | None] = {
    canonical_repo("core"): ProducerSpec(
        repository=canonical_repo("core"),
        workflow="verify-pr.yml",
        ref="main",
        produced_statuses=("harness/verify", "external/verify"),
        inputs=_fah_core_producer_inputs,
        note="core / verify-pr: trusted harness/verify + external verify dispatch",
    ),
    canonical_repo("verify"): ProducerSpec(
        repository=canonical_repo("verify"),
        workflow="verify.yml",
        ref="main",
        produced_statuses=("external/verify",),
        inputs=_fah_verify_producer_inputs,
        note="external / verify: ставит external/verify, harness/verify не производит",
    ),
    canonical_repo("work"): None,
    canonical_repo("shell"): None,
    canonical_repo("console"): None,
    canonical_repo("connection"): None,
    canonical_repo("manage"): None,
    canonical_repo("docs"): None,
    f"{OWNER}/dev-oauth": None,
}


def producer_spec(repository: str) -> ProducerSpec | None:
    normalized = normalize_repo(repository)
    if normalized in PRODUCERS:
        return PRODUCERS[normalized]
    return PRODUCERS.get(repository)


# -------------------------------------------------------------------- event
@dataclass(frozen=True)
class EventContext:
    name: str = ""
    workflow_name: str = ""
    workflow_path: str = ""
    run_id: int = 0
    status: str = ""
    conclusion: str = ""
    # repository_dispatch: event_type и (только для валидного
    # producer-complete) advisory координаты завершившегося producer'а.
    dispatch_action: str = ""
    producer: dict[str, Any] | None = None

    @property
    def producer_complete(self) -> bool:
        """Валидированный repository_dispatch producer-complete."""
        return (
            self.name == "repository_dispatch"
            and self.dispatch_action == PRODUCER_COMPLETE_ACTION
            and self.producer is not None
        )

    @property
    def is_merger_workflow(self) -> bool:
        if self.workflow_name == MERGER_WORKFLOW_NAME:
            return True
        return self.workflow_path.endswith("/" + MERGER_WORKFLOW_FILE)

    @property
    def is_train_workflow(self) -> bool:
        if self.workflow_name == TRAIN_WORKFLOW_NAME:
            return True
        return self.workflow_path.endswith("/" + TRAIN_WORKFLOW_FILE)

    @property
    def is_ci_workflow(self) -> bool:
        """Частый heartbeat `ci`: будит цикл, но не является merger'ом."""
        if self.workflow_name == CI_WORKFLOW_NAME:
            return True
        return self.workflow_path.endswith("/" + CI_WORKFLOW_FILE)

    @property
    def ignored(self) -> bool:
        """workflow_run от собственного workflow не должен запускать цикл."""
        if self.name != "workflow_run":
            return False
        if self.is_train_workflow:
            return True
        return not (self.is_merger_workflow or self.is_ci_workflow)

    def as_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "name": self.name,
            "workflow": self.workflow_name or self.workflow_path,
            "run_id": self.run_id,
            "status": self.status,
            "conclusion": self.conclusion,
        }
        if self.dispatch_action:
            data["action"] = self.dispatch_action
        if self.producer is not None:
            data["producer"] = dict(self.producer)
        return data


def producer_complete_payload(raw: Any) -> dict[str, Any] | None:
    """Строгая форма ``client_payload`` producer-complete; None = невалиден.

    Payload -- advisory координаты для лога/трассировки: train НЕ принимает
    по нему решений, все dispatch'и заново выводятся из API-чтений под
    обычными гейтами. Валидация нужна только затем, чтобы произвольный или
    битый ``repository_dispatch`` не включал apply-режим: неизвестные
    поля игнорируются, обязательные -- строго проверяются, а неверно
    типизированные опциональные отклоняют payload целиком (fail-closed).
    """
    if not isinstance(raw, dict):
        return None
    repository = raw.get("repository")
    pr = raw.get("pr")
    head_sha = raw.get("head_sha")
    if not isinstance(repository, str) or not mdm.REPO_RE.fullmatch(repository):
        return None
    if isinstance(pr, bool) or not isinstance(pr, int) or pr <= 0:
        return None
    if not isinstance(head_sha, str) or not mdm.SHA_RE.fullmatch(head_sha):
        return None
    producer: dict[str, Any] = {
        "repository": repository,
        "pr": pr,
        "head_sha": head_sha,
    }
    workflow = raw.get("workflow")
    if workflow is not None:
        if (
            not isinstance(workflow, str)
            or not workflow.strip()
            or len(workflow) > 200
        ):
            return None
        producer["workflow"] = workflow.strip()
    run_id = raw.get("run_id")
    if run_id is not None:
        if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id <= 0:
            return None
        producer["run_id"] = run_id
    return producer


def read_event(name: str, path: str | None) -> EventContext:
    """Разобрать GITHUB_EVENT_PATH; вне Actions payload пустой."""
    if not name:
        return EventContext()
    if not path or not Path(path).is_file():
        return EventContext(name=name)
    try:
        # GITHUB_EVENT_PATH — файл раннера Actions (оператор-локальный
        # доверенный вход): symlink-follow допустим, размер ограничен.
        payload = json.loads(
            cg._read_bounded_text(Path(path), follow_symlinks=True)
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise MergeTrainError(f"не читается event payload {path}: {exc}") from exc
    if not isinstance(payload, dict):
        return EventContext(name=name)
    if name == "repository_dispatch":
        # event_type приходит в ``action``, координаты -- в client_payload.
        # Валидируется только producer-complete; всё остальное -- dry_run.
        action = payload.get("action")
        action_text = action if isinstance(action, str) else ""
        producer = None
        if action_text == PRODUCER_COMPLETE_ACTION:
            producer = producer_complete_payload(payload.get("client_payload"))
        return EventContext(
            name=name, dispatch_action=action_text, producer=producer
        )
    run = payload.get("workflow_run")
    if not isinstance(run, dict):
        return EventContext(name=name)
    run_id = run.get("id")
    return EventContext(
        name=name,
        workflow_name=str(run.get("name") or ""),
        workflow_path=str(run.get("path") or ""),
        run_id=int(run_id) if isinstance(run_id, int) and run_id > 0 else 0,
        status=str(run.get("status") or ""),
        conclusion=str(run.get("conclusion") or ""),
    )


def resolve_mode(
    *,
    event_name: str,
    dry_run: bool,
    apply: bool,
    producer_complete: bool = False,
) -> str:
    """Явные флаги сильнее default'а; event-driven default = apply.

    Apply-default получают только события, которые действительно несут
    завершение работы: ``workflow_run`` и ВАЛИДИРОВАННЫЙ
    ``repository_dispatch`` producer-complete. Неизвестный event_type или
    битый payload остаётся dry_run: произвольный dispatch не повод
    что-то запускать.
    """
    if dry_run and apply:
        raise MergeTrainError("--dry-run и --apply взаимоисключающие")
    if apply:
        return "apply"
    if dry_run:
        return "dry_run"
    if event_name == "workflow_run":
        return "apply"
    if event_name == "repository_dispatch" and producer_complete:
        return "apply"
    return "dry_run"


def enforce_dispatch_ref(event_name: str, ref: str) -> None:
    """Ручной workflow_dispatch разрешён только с default branch.

    workflow_dispatch можно запустить на произвольной ветке (UI/API ``ref``),
    и GitHub исполняет workflow И скрипты из этого ref'а, выдавая им секреты и
    App-токен: ветка могла бы подменить шаги и забрать
    ``MANAGE_APP_PRIVATE_KEY``. ``merge-train.yml`` уже ограничивает dispatch
    job-guard'ом; здесь defense in depth -- fail-closed до любых GitHub-
    вызовов. ``workflow_run`` и ``schedule`` GitHub по дизайну исполняет из
    default branch, их не трогаем. Пустой REF для dispatch тоже отказ: это
    значит, что окружение не подтвердило default branch.
    """
    if event_name != "workflow_dispatch":
        return
    if ref != DEFAULT_BRANCH_REF:
        raise MergeTrainError(
            "workflow_dispatch разрешён только с "
            f"{DEFAULT_BRANCH_REF}, GITHUB_REF={ref or 'missing'}: "
            "dispatch с ветки исполняет её workflow/скрипт с секретами"
        )


# --------------------------------------------------------------------- runs
def list_workflow_runs(
    gh_read: Any,
    repo: str,
    workflow_file: str,
    *,
    max_runs: int | None = None,
    status: str | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Runs workflow'а, новые первыми: ``(runs, complete)``.

    ``max_runs=None`` -- листать до конца списка (в пределах MAX_RUN_PAGES):
    occupancy обязана видеть ВСЕ active runs, а не только верхнее окно.
    ``max_runs`` обрезает выборку до окна (история, ожидание run'а) -- это
    осознанно неполный список для тех, кому полнота не нужна.

    ``complete`` False, когда в выборке могли остаться невидимые runs:
    достигнут MAX_RUN_PAGES с полной последней страницей, а ``total_count``
    не доказывает, что список исчерпан. Старый active run мог выпасть из
    окна, и dispatch в его lane отменил бы pending, поэтому вызывающий
    обязан трактовать неполноту консервативно (block_all, fail-closed).
    """
    runs: list[dict[str, Any]] = []
    total_count: int | None = None
    page = 1
    while page <= MAX_RUN_PAGES:
        if max_runs is not None and len(runs) >= max_runs:
            complete = total_count is not None and len(runs) >= total_count
            return runs[:max_runs], complete
        url = (
            f"/repos/{repo}/actions/workflows/{workflow_file}/runs"
            f"?per_page=100&page={page}"
        )
        if status:
            url += f"&status={status}"
        data = gh_read.get(url) or {}
        if not isinstance(data, dict):
            raise MergeTrainError("GitHub вернул неожиданный payload workflow runs")
        page_runs = data.get("workflow_runs") or []
        if not isinstance(page_runs, list):
            raise MergeTrainError("GitHub вернул неожиданный payload workflow runs")
        count = data.get("total_count")
        if isinstance(count, int) and count >= 0:
            total_count = count
        runs.extend(run for run in page_runs if isinstance(run, dict))
        if len(page_runs) < 100:
            return runs, True
        page += 1
    complete = total_count is not None and len(runs) >= total_count
    return runs, complete


def list_active_workflow_runs(
    gh_read: Any,
    repo: str,
    workflow_file: str,
) -> tuple[list[dict[str, Any]], bool]:
    """Только active runs выбранных статусов, полными списками по статусу.

    Occupancy/dedup обязаны видеть все active runs, но не всю историю:
    нефильтрованный список за MAX_RUN_PAGES страниц при >1000 runs
    навсегда неполон, и консервативный block-all останавливал все
    lane-диспатчи. Каждый status-список крошечный (активных runs единицы),
    полнота доказуема по короткой последней странице. Неполнота любого
    status-списка -- общий результат неполон (fail-closed, как прежде).
    """
    runs: list[dict[str, Any]] = []
    complete = True
    seen_ids: set[int] = set()
    for status in sorted(ACTIVE_STATUSES):
        part, part_complete = list_workflow_runs(
            gh_read, repo, workflow_file, status=status
        )
        for run in part:
            run_id = _run_int_id(run)
            if run_id > 0:
                if run_id in seen_ids:
                    continue
                seen_ids.add(run_id)
            runs.append(run)
        complete = complete and part_complete
    return runs, complete


def _run_int_id(run: dict[str, Any]) -> int:
    try:
        return int(run.get("id") or 0)
    except (TypeError, ValueError):
        return 0


def parse_run_lane(run: dict[str, Any]) -> str | None:
    """Lane из run-name ``manual-dev-merge <lane> <channel_id> <sha>``.

    GitHub кладёт run-name в ``display_title`` (``name`` остаётся именем
    workflow), поэтому смотрим оба поля: точное API-поле с run-name могло
    меняться, а строгий формат (префикс + канонический owner/repo вторым
    токеном) защищает от случайного совпадения с commit message. Всё, что не
    распознано, -- None: вызывающий обязан трактовать такой run консервативно.
    """
    for key in ("display_title", "name"):
        title = str(run.get(key) or "").strip()
        if not title:
            continue
        tokens = title.split()
        if len(tokens) < 2 or tokens[0] != MERGER_RUN_NAME_PREFIX:
            continue
        lane = tokens[1]
        if mdm.REPO_RE.fullmatch(lane):
            return lane
    return None


def parse_run_channel(run: dict[str, Any]) -> str | None:
    """channel_id из run-name ``manual-dev-merge <lane> <channel_id> <sha>``.

    Тот же строгий формат, что у ``parse_run_lane``: префикс и канонический
    owner/repo вторым токеном. channel_id -- третий токен. None, если
    run-name не в этом формате (старый run без channel_id): такой run нельзя
    приписать каналу, и дедуп по каналу его не учитывает.
    """
    for key in ("display_title", "name"):
        title = str(run.get(key) or "").strip()
        if not title:
            continue
        tokens = title.split()
        if len(tokens) < 3 or tokens[0] != MERGER_RUN_NAME_PREFIX:
            continue
        if not mdm.REPO_RE.fullmatch(tokens[1]):
            continue
        channel_id = tokens[2]
        if channel_id:
            return channel_id
    return None


def parse_run_sha(run: dict[str, Any]) -> str | None:
    """expected_head_sha из run-name ``manual-dev-merge <lane> <channel> <sha>``.

    Четвёртый токен -- exact head SHA PR, для которого merger запущен. Нужен
    bootstrap-дедупу policy-PR: run-name виден в runs API и для active, и для
    completed run'ов, у которых result-artifact уже недоступен.
    """
    for key in ("display_title", "name"):
        title = str(run.get(key) or "").strip()
        if not title:
            continue
        tokens = title.split()
        if len(tokens) < 4 or tokens[0] != MERGER_RUN_NAME_PREFIX:
            continue
        if not mdm.REPO_RE.fullmatch(tokens[1]):
            continue
        sha = tokens[3]
        if mdm.SHA_RE.fullmatch(sha):
            return sha
    return None


def channel_occupancy(
    runs: list[dict[str, Any]],
) -> dict[str, tuple[int, ...]]:
    """channel_id -> id активных merger runs этого канала.

    Дедуп по каналу, а не по lane: lane-лимит не мешает двум dispatch'ам
    одного channel_id (лимит > 1, гонка двух train-прогонов, задержка runs
    API). Повторный run для уже active канала бесполезен: merger всё равно
    увидит тот же PR, а после успешного merge второй run падает «PR не open».
    """
    active: dict[str, list[int]] = {}
    for run in runs:
        if str(run.get("status") or "") not in ACTIVE_STATUSES:
            continue
        channel_id = parse_run_channel(run)
        if channel_id is None:
            continue
        run_id = _run_int_id(run)
        active.setdefault(channel_id, []).append(run_id)
    return {
        channel_id: tuple(run_ids) for channel_id, run_ids in active.items()
    }


@dataclass(frozen=True)
class LaneOccupancy:
    """Занятость полос merger'а по активным runs.

    ``active_lanes`` -- casefold'нутые lane распознанных активных runs, по
    элементу на КАЖДЫЙ run: их число и есть занятость полосы, поэтому лимит
    ``HARNESS_MERGER_LANE_CONCURRENCY`` сравнивается с count, а не с
    булевым «занята». Регистр сравниваем без учёта: merger различает
    ``Owner/Repo`` как другую полосу, и train не должен считать такую
    полосу свободной. ``block_all`` -- есть активный run без
    распознаваемого lane: старый workflow без run-name, ручной запуск с
    alias-формой и т.п. Такой run мог занять любую реальную полосу,
    поэтому безопасный default -- считать все lane исчерпанными.

    ``truncated`` -- список runs неполон (лимит страниц API): старые
    active runs могли не попасть в выборку. Доказать, что в lane есть
    ёмкость, нельзя, поэтому это тоже блокирует все lane (fail-closed).
    """

    active_lanes: tuple[str, ...] = ()
    block_all: bool = False
    run_ids: tuple[int, ...] = ()
    truncated: bool = False

    @property
    def lanes(self) -> frozenset[str]:
        """Занятые lane без кратности -- для плана и причин."""
        return frozenset(self.active_lanes)

    def lane_count(self, lane: str) -> int:
        folded = lane.casefold()
        return sum(1 for active in self.active_lanes if active == folded)

    def remaining(self, lane: str, limit: int = 1) -> int:
        """Сколько ещё dispatch'ей в lane допустимо при лимите.

        При неполном списке runs или нераспознанном active run'е -- 0:
        доказать наличие ёмкости нельзя (fail-closed).
        """
        if self.block_all or self.truncated:
            return 0
        return max(0, max(1, limit) - self.lane_count(lane))

    def is_busy(self, lane: str, *, limit: int = 1) -> bool:
        return self.remaining(lane, limit) <= 0


def lane_occupancy(
    runs: list[dict[str, Any]], *, truncated: bool = False
) -> LaneOccupancy:
    """Карта занятых lane по активным (queued/in_progress/...) merger runs.

    ``truncated`` приходит от неполной выборки runs и блокирует все lane.
    """
    active_lanes: list[str] = []
    run_ids: list[int] = []
    block_all = False
    for run in runs:
        if str(run.get("status") or "") not in ACTIVE_STATUSES:
            continue
        run_id = _run_int_id(run)
        if run_id > 0:
            run_ids.append(run_id)
        lane = parse_run_lane(run)
        if lane is None:
            block_all = True
        else:
            active_lanes.append(lane.casefold())
    return LaneOccupancy(
        tuple(active_lanes), block_all, tuple(run_ids), truncated
    )


def lane_busy_reason(lane: str, occupancy: LaneOccupancy) -> str:
    runs = ", ".join(str(run_id) for run_id in occupancy.run_ids) or "?"
    if occupancy.truncated:
        return (
            "перед dispatch: список merger runs неполон (лимит страниц API) — "
            "старые active runs могли не попасть в выборку; консервативно "
            f"заняты все lane (видны runs: {runs})"
        )
    if occupancy.block_all:
        return (
            "перед dispatch: есть active merger run без распознаваемого lane "
            f"в run-name (runs: {runs}) — консервативно заняты все lane"
        )
    return (
        f"перед dispatch lane {lane} уже занята active merger run "
        f"(runs: {runs})"
    )


# ------------------------------------------------------- dispatch history
@dataclass(frozen=True)
class DispatchRecord:
    run_id: int
    status: str
    conclusion: str
    head_sha: str
    merged: bool
    meta_review_dispatched: bool = False
    # Последний meta-review run, который видел merger, и первый unavailable
    # run этого dispatch'а (поля result-artifact'а). По ним train отличает
    # failure из-за недоступного reviewer'а от прочих: свежий success с
    # большим id -- recovery-proof, разрешающий один новый dispatch.
    review_run_id: int = 0
    review_unavailable_run_id: int = 0
    # PR-M1: ключ и класс попытки для персистентного счётчика
    # (channel, pr, exact head SHA, stage). Поля -- из result-artifact; старые
    # artifact'ы без них дают пустые значения и считаются по SHA.
    channel_id: str = ""
    pr: int = 0
    review_class: str = ""  # unavailable | stale | reject | approved | ...
    error_class: str = ""  # infra | retryable | owner | content | ""
    # Сигнал (review-fix/merge-failure) не доставлен в fah-core: это
    # retryable-сбой доставки, а не вердикт merge. Дедуп review-fix такой
    # прогон не запирает -- train повторяет merger в пределах cap'а.
    forward_failed: bool = False


def dispatch_stage(record: DispatchRecord) -> str:
    """Стадия попытки merger'а -- четвёртый ключ счётчика повторов.

    ``failure`` и ``cancelled`` расходуют dispatch-попытку одинаково: отмена
    тоже потратила прогон, и не считать её значило бы разрешить бесконечный
    цикл dispatch -> cancelled -> dispatch. При этом сама history-логика
    (решение о повторе) смотрит только ``failure``: cancelled не создаёт
    failure-барьер и не запирает SHA -- cap лишь ограничивает число попыток.
    Прочие conclusion'ы (success без merge, skipped, ...) попыткой не считаются.
    """
    if record.merged:
        return "merged"
    if record.conclusion not in ("failure", "cancelled"):
        return "conclusion:" + (record.conclusion or "unknown")
    if record.review_class in ("unavailable", "stale"):
        return STAGE_META_REVIEW
    if record.forward_failed:
        # Недоставленный сигнал -- попытка стадии merge-failure независимо от
        # того, успел ли merger зафиксировать meta_review_dispatched: повтор
        # ограничен merge-failure cap'ом, а не pre-review.
        return STAGE_MERGE_FAILURE
    if not record.meta_review_dispatched:
        return STAGE_PRE_REVIEW
    if record.error_class in ("infra", "retryable"):
        return STAGE_MERGE_FAILURE
    if record.error_class:
        return "merge_failure_" + record.error_class
    return "post_review"


def _result_int(result: dict[str, Any], key: str) -> int:
    """Неотрицательный int из result-artifact; мусор/отсутствие -> 0."""
    try:
        value = int(result.get(key) or 0)
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


def _read_http_bounded(response: Any, url: str) -> bytes:
    # Читаем не больше MAX_ARTIFACT_BYTES + 1: превышение — fail-closed.
    raw = response.read(MAX_ARTIFACT_BYTES + 1)
    if len(raw) > MAX_ARTIFACT_BYTES:
        raise MergeTrainError(
            f"artifact {url.split('?', 1)[0]} too large "
            f"(> {MAX_ARTIFACT_BYTES} bytes; fail-closed)"
        )
    return raw


# Result-artifact merge-train — единицы КБ (history только оптимизация/лог);
# zip с artisan-логами может быть больше, поэтому 16 МиБ с запасом.
MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
# JSON-блок review-fix ledger в комментарии PR: GitHub ограничивает тело
# комментария 64 KiB символов, 256 KiB — с запасом; больше — fail-closed
# (merge отложен), без парсинга гигантского блока.
MAX_REVIEW_FIX_LEDGER_BYTES = 256 * 1024
# fah.config.yml из checkout (доверенный оператор-локальный конфиг, ~8 КБ):
# symlink-follow допустим, лимит выровнен с scripts/harness_config.MAX_FILE_BYTES.
MAX_CONFIG_FILE_BYTES = 256 * 1024


def _download_artifact_bytes(gh_read: Any, url: str) -> bytes:
    """Скачать artifact zip: DI-хук ``download`` или raw HTTP с токеном."""
    download = getattr(gh_read, "download", None)
    if callable(download):
        raw = download(url)
        if len(raw) > MAX_ARTIFACT_BYTES:
            raise MergeTrainError(
                f"artifact too large ({len(raw)} > {MAX_ARTIFACT_BYTES} bytes; "
                "fail-closed)"
            )
        return raw
    token = str(getattr(gh_read, "token", "") or "")
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "free-autonomy-harness-merge-train",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=60) as response:
            return _read_http_bounded(response, url)
    except urllib.error.HTTPError as exc:
        if exc.code not in (301, 302, 303, 307, 308):
            raise
        location = exc.headers.get("Location", "")
        if not location:
            raise
        # Presigned storage URL: Authorization на чужой host отправлять нельзя.
        # Явный Request без заголовков -- токен остаётся только у api.github.com.
        redirect = urllib.request.Request(location)
        with urllib.request.urlopen(redirect, timeout=60) as response:
            return _read_http_bounded(response, url)


def artifact_result(gh_read: Any, artifact: dict[str, Any]) -> dict[str, Any] | None:
    """Прочитать manual-dev-merge-result.json из artifact zip (best-effort)."""
    url = str(artifact.get("archive_download_url") or "")
    if not url:
        return None
    try:
        raw = _download_artifact_bytes(gh_read, url)
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            for name in archive.namelist():
                if name.endswith("manual-dev-merge-result.json"):
                    data = json.loads(archive.read(name))
                    return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001 -- history только оптимизация/лог
        return None
    return None


def run_result(gh_read: Any, repo: str, run: dict[str, Any]) -> dict[str, Any] | None:
    """expected_head_sha/merged из result-artifact завершённого run'а.

    Workflow run payload НЕ содержит inputs workflow_dispatch, поэтому
    единственный durable след входа -- artifact, который merger грузит
    всегда (``if: always()``).
    """
    run_id = _run_int_id(run)
    if run_id <= 0 or str(run.get("status") or "") != "completed":
        return None
    try:
        artifacts = gh_read.get(
            f"/repos/{repo}/actions/runs/{run_id}/artifacts"
        ) or {}
    except GitHubError:
        return None
    if not isinstance(artifacts, dict):
        return None
    for artifact in artifacts.get("artifacts") or []:
        if not isinstance(artifact, dict):
            continue
        if str(artifact.get("name") or "") != RESULT_ARTIFACT:
            continue
        if artifact.get("expired"):
            continue
        return artifact_result(gh_read, artifact)
    return None


class RunHistory:
    """Ленивый индекс expected_head_sha -> dispatch records по recent runs."""

    def __init__(
        self,
        gh: Any,
        repo: str,
        runs: list[dict[str, Any]],
        *,
        limit: int,
    ) -> None:
        self._gh_read = gh
        self._repo = repo
        self._runs = runs[: max(0, limit)]
        self._records: dict[str, list[DispatchRecord]] | None = None
        self.unattributed: list[int] = []

    def _build(self) -> None:
        records: dict[str, list[DispatchRecord]] = {}
        for run in self._runs:
            if str(run.get("status") or "") != "completed":
                continue
            result = run_result(self._gh_read, self._repo, run)
            if not isinstance(result, dict):
                self.unattributed.append(_run_int_id(run))
                continue
            head_sha = str(result.get("expected_head_sha") or "")
            if not mdm.SHA_RE.fullmatch(head_sha):
                self.unattributed.append(_run_int_id(run))
                continue
            if result.get("deferred") is True:
                # Отложенный merge (unconfirmed-лейбл): не потраченная
                # попытка и не failure-барьер -- после снятия лейбла SHA
                # оценивается заново.
                continue
            review_unavailable_run_id = _result_int(
                result, "review_unavailable_run_id"
            )
            review_class = str(result.get("review_class") or "")
            review_text = str(result.get("review") or "").casefold()
            if not review_class:
                if (
                    review_unavailable_run_id
                    or "unavailable" in review_text
                ):
                    review_class = "unavailable"
                elif any(
                    marker in review_text
                    for marker in _STALE_REVIEW_MARKERS
                ):
                    review_class = "stale"
                elif "reject" in review_text:
                    review_class = "reject"
            signal = result.get("merge_failure_signal")
            signal_class = (
                str(signal.get("error_class") or "")
                if isinstance(signal, dict)
                else ""
            )
            # Недоставленный сигнал важнее класса самого merge-сбоя: повтор
            # нужен для доставки, а не для переоценки вердикта.
            forward = result.get("forward_error")
            forward_class = (
                str(forward.get("error_class") or "")
                if isinstance(forward, dict)
                else ""
            )
            error_class = (
                forward_class
                or signal_class
                or str(result.get("error_class") or "")
            )
            records.setdefault(head_sha, []).append(
                DispatchRecord(
                    run_id=_run_int_id(run),
                    status=str(run.get("status") or ""),
                    conclusion=str(run.get("conclusion") or ""),
                    head_sha=head_sha,
                    merged=bool(result.get("merged")),
                    meta_review_dispatched=bool(
                        result.get("meta_review_dispatched")
                    ),
                    review_run_id=_result_int(result, "review_run_id"),
                    review_unavailable_run_id=review_unavailable_run_id,
                    channel_id=str(result.get("channel_id") or ""),
                    pr=_result_int(result, "pr"),
                    review_class=review_class,
                    error_class=error_class,
                    forward_failed=forward_class in ("infra", "retryable"),
                )
            )
        self._records = records

    def for_sha(self, head_sha: str) -> list[DispatchRecord]:
        if self._records is None:
            self._build()
        return list((self._records or {}).get(head_sha, []))

    def attempts(
        self, *, channel_id: str, pr: int, head_sha: str, stage: str
    ) -> int:
        """Сколько попыток merger'а уже зафиксировано для ключа.

        Ключ -- (channel, pr, exact head SHA, stage). Счётчик персистентен
        между тиками: RunHistory каждый прогон заново строится из runs
        истории, а не хранится в памяти. Старые artifact'ы без channel/pr
        считаются по SHA -- консервативно и без потери истории.
        """
        return sum(
            1
            for record in self.for_sha(head_sha)
            if dispatch_stage(record) == stage
            and (not record.channel_id or record.channel_id == channel_id)
            and (not record.pr or record.pr == pr)
        )


# ------------------------------------------------------------------- review
@dataclass(frozen=True)
class ReviewState:
    kind: str  # none | reject | unavailable | stale | success | pending
    reason: str
    unavailable_count: int = 0
    run_id: int = 0


# Вердикт относится к ПРЕЖНЕМУ head (force-push во время review): это не
# content reject -- замечаний к содержимому нет, нужен новый прогон на новом
# head. Маркеры -- точные фразы fah-verify (та же семантика, что у merger'а:
# stale не кешируется как reject и повторяется как unavailable).
_STALE_REVIEW_MARKERS = (
    "head changed during review",
    "not valid for the current head",
    "stale head",
)


def _review_output_text(run: dict[str, Any]) -> str:
    output = run.get("output")
    if not isinstance(output, dict):
        return ""
    return (
        f"{output.get('title') or ''}\n{output.get('summary') or ''}"
    ).casefold()


def review_is_stale(run: dict[str, Any]) -> bool:
    """Completed ``failure`` с маркером «вердикт не для текущего head».

    Такой run НЕ reject: кешировать его нельзя (иначе новый head навсегда
    заблокирован), а повтор на этом SHA ограничен общим merger-attempt cap'ом
    (как unavailable). Реализация локальная до merge stale-класса в
    manual_dev_merge.py (PR #161), чтобы не зависеть от несмерженного кода.
    """
    if str(run.get("status") or "") != "completed":
        return False
    if str(run.get("conclusion") or "") != "failure":
        return False
    text = _review_output_text(run)
    return any(marker in text for marker in _STALE_REVIEW_MARKERS)


def classify_meta_review(
    gh_read: Any,
    policy: mdm.ChannelPolicy,
    head_sha: str,
    reviewer_app_id: int,
) -> ReviewState:
    """Классификация ровно теми же правилами, что и внутри merger'а.

    ``_review_is_reject``/``_review_is_unavailable`` импортируются из
    manual_dev_merge, чтобы train и merger не разошлись в трактовке verdict.
    Без известного App ID reviewer'а любой failure считается reject
    (fail-closed: provenance проверить нельзя).
    """
    runs = mdm.list_check_runs(
        gh_read, policy.repository, head_sha, mdm.REVIEW_CHECK_NAME
    )
    if reviewer_app_id > 0:
        candidates = mdm.review_runs_for_sha(runs, head_sha, reviewer_app_id, set())
    else:
        candidates = [
            run
            for run in runs
            if str(run.get("name") or "") == mdm.REVIEW_CHECK_NAME
            and str(run.get("head_sha") or "") == head_sha
        ]
    if not candidates:
        return ReviewState(kind="none", reason="meta-review на exact SHA ещё нет")
    latest = max(candidates, key=mdm._run_id)
    # Счётчик -- unavailable-run'ы ПОДРЯД после последнего успешного
    # meta-review на exact SHA. Свежий success -- recovery-proof: reviewer
    # снова отвечает, и старые unavailable больше не блокируют dispatch.
    # Reject счётчик не сбрасывает: reject терминален (ветки ниже) и не
    # ретраится. Новый head SHA считается с нуля автоматически: check run'ы
    # читаются только для exact SHA.
    last_success_id = max(
        (
            mdm._run_id(run)
            for run in candidates
            if str(run.get("status") or "") == "completed"
            and str(run.get("conclusion") or "") == "success"
        ),
        default=0,
    )
    unavailable_count = sum(
        1
        for run in candidates
        if mdm._review_is_unavailable(run)
        and mdm._run_id(run) > last_success_id
    )
    status = str(latest.get("status") or "")
    conclusion = str(latest.get("conclusion") or "")
    run_id = mdm._run_id(latest)
    if status != "completed":
        return ReviewState(
            kind="pending",
            reason=f"meta-review ещё выполняется ({status or 'missing'}), check id={run_id}",
            unavailable_count=unavailable_count,
            run_id=run_id,
        )
    if reviewer_app_id <= 0 and conclusion == "failure":
        return ReviewState(
            kind="reject",
            reason=(
                f"meta-review failure без известного reviewer App ID — "
                f"трактуется как reject (fail-closed), check id={run_id}"
            ),
            unavailable_count=unavailable_count,
            run_id=run_id,
        )
    if mdm._review_is_unavailable(latest):
        return ReviewState(
            kind="unavailable",
            reason=(
                f"meta-review verdict=unavailable (check id={run_id}); "
                f"unavailable подряд после последнего success: {unavailable_count}"
            ),
            unavailable_count=unavailable_count,
            run_id=run_id,
        )
    if review_is_stale(latest):
        # Stale -- не reject: вердикт относился к прежнему head. Кеш reject
        # не создаётся, повтор ограничен merger-attempt cap'ом.
        return ReviewState(
            kind="stale",
            reason=(
                f"meta-review verdict=stale (head changed, check id={run_id}); "
                "не reject: нужен прогон на текущем head"
            ),
            unavailable_count=unavailable_count,
            run_id=run_id,
        )
    if mdm._review_is_reject(latest):
        return ReviewState(
            kind="reject",
            reason=(
                f"cached meta-review reject на exact SHA: check id={run_id}; "
                "нужен новый SHA после исправления причин reject"
            ),
            unavailable_count=unavailable_count,
            run_id=run_id,
        )
    if conclusion == "success":
        return ReviewState(
            kind="success",
            reason=f"старый meta-review success (check id={run_id})",
            unavailable_count=unavailable_count,
            run_id=run_id,
        )
    return ReviewState(
        kind="reject",
        reason=(
            f"meta-review завершён {conclusion or 'none'} без unavailable-признака "
            f"– трактуется как reject, check id={run_id}"
        ),
        unavailable_count=unavailable_count,
        run_id=run_id,
    )


# ----------------------------------------------------------------- producer
@dataclass(frozen=True)
class ProducerState:
    # ready | missing | pending | stale_pending | failure |
    # failure_retryable | no_mapping | unknown
    kind: str
    reason: str
    spec: ProducerSpec | None = None
    required: tuple[str, ...] = ()
    statuses: dict[str, str] = field(default_factory=dict)
    # PR-M1: сколько producer-попыток уже было (distinct target_url статусов)
    # и класс последнего сбоя (retryable/owner/unknown).
    attempts: int = 0
    # Возраст самой свежей producer-попытки на exact head SHA в минутах
    # (None -- дат нет); вход cooldown-окна бюджета попыток.
    attempt_age_minutes: float | None = None
    failure_class: str = ""
    # Snap-audit классификации (used/reason/model/class/confidence): только
    # наблюдаемость, решение принимает retry-политика по failure_class.
    snap: dict[str, Any] = field(default_factory=dict)


def status_history(
    gh_read: Any, repository: str, head_sha: str
) -> list[dict[str, Any]]:
    """Все commit-statuses exact SHA, новые первыми (сырые записи API)."""
    data = gh_read.get(
        f"/repos/{repository}/commits/{head_sha}/statuses?per_page=100"
    ) or []
    if not isinstance(data, list):
        raise MergeTrainError("GitHub вернул неожиданный payload commit statuses")
    return [item for item in data if isinstance(item, dict)]


def latest_status_items(
    history: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Последняя запись каждого context (API отдаёт новые первыми)."""
    latest: dict[str, dict[str, Any]] = {}
    for item in history:
        context = str(item.get("context") or "")
        if context and context not in latest:
            latest[context] = item
    return latest


def latest_status_contexts_from(
    history: list[dict[str, Any]],
) -> dict[str, str]:
    return {
        context: str(item.get("state") or "")
        for context, item in latest_status_items(history).items()
    }


def latest_status_contexts(
    gh_read: Any, repository: str, head_sha: str
) -> dict[str, str]:
    """Последний state каждого commit-status context на exact SHA."""
    return latest_status_contexts_from(
        status_history(gh_read, repository, head_sha)
    )


def producer_status_attempts(
    history: list[dict[str, Any]], contexts: tuple[str, ...]
) -> int:
    """Сколько producer-прогонов уже было: distinct target_url по contexts.

    Каждый dispatch producer'а ставит commit status с target_url своего
    workflow run'а, поэтому число разных target_url = число попыток
    (персистентно в GitHub, без локального состояния). Записи без target_url
    считаются как отдельные статусы -- консервативный fallback.
    """
    wanted = set(contexts)
    urls: set[str] = set()
    entries = 0
    for item in history:
        if str(item.get("context") or "") not in wanted:
            continue
        entries += 1
        target = str(item.get("target_url") or "").strip()
        if target:
            urls.add(target)
    return len(urls) if urls else entries


def _status_timestamp(item: dict[str, Any]) -> float | None:
    """Unix-время commit status'а (updated_at/created_at); None -- нет даты."""
    raw = str(item.get("updated_at") or item.get("created_at") or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def producer_attempt_window(
    history: list[dict[str, Any]],
    contexts: tuple[str, ...],
    *,
    cooldown_minutes: float,
    now: float | None = None,
) -> tuple[int, float | None]:
    """Бюджет producer-попыток на exact head SHA: ``(attempts, newest_age)``.

    history -- статусы exact head SHA, поэтому смена head автоматически
    начинает бюджет заново. Попытка = distinct target_url (как в
    ``producer_status_attempts``). В окно cooldown'а попадают только
    попытки не старше ``cooldown_minutes``; статусы без timestamp считаются
    консервативно (в окне), чтобы отсутствие даты не открывало tight-loop.
    ``newest_age`` -- возраст самой свежей попытки в минутах (None -- дат
    нет).
    """
    wanted = set(contexts)
    urls: dict[str, float | None] = {}
    bare: list[float | None] = []
    for item in history:
        if str(item.get("context") or "") not in wanted:
            continue
        stamp = _status_timestamp(item)
        target = str(item.get("target_url") or "").strip()
        if target:
            previous = urls.get(target)
            if previous is None or (stamp is not None and stamp > previous):
                urls[target] = stamp
        else:
            bare.append(stamp)
    attempts: list[float | None]
    if urls:
        attempts = list(urls.values())
    else:
        attempts = bare
    current = time.time() if now is None else now
    window_seconds = max(0.0, float(cooldown_minutes)) * 60.0
    in_window = 0
    newest: float | None = None
    for stamp in attempts:
        if stamp is not None and (newest is None or stamp > newest):
            newest = stamp
    for stamp in attempts:
        if stamp is None:
            in_window += 1
            continue
        age = max(0.0, current - stamp)
        if window_seconds <= 0 or age < window_seconds:
            in_window += 1
    newest_age = (
        max(0.0, (current - newest) / 60.0) if newest is not None else None
    )
    return in_window, newest_age


_PRODUCER_RETRYABLE_MARKERS = (
    "[infra]",
    "timeout",
    "timed out",
    "429",
    "rate limit",
    "server error",
    "network",
)
_PRODUCER_OWNER_MARKERS = (
    "[owner]",
    "permission",
    "401",
    "403",
    "forbidden",
    "configuration",
    "invalid token",
    "invalid app",
    "invalid app token",
)

# Структурированный суффикс класса в description, который ставит
# verify_pr._failure_description: "… [infra]" | "… [content]".
# Он авторитетнее текстовых маркеров: benign-текст («check result invalid»,
# «plan invalid») больше не маскирует инфра-класс, а content-класс честно
# объявляет, что повтор не поможет.
_PRODUCER_FAILURE_CLASS_SUFFIX_RE = re.compile(r"\[(infra|content)\]\s*$")

# Snap -- decision-слой для НЕОДНОЗНАЧНОГО producer-сбоя, а не замена
# маркерам. Детерминированная классификация по тексту статуса авторитетна:
# Snap спрашивается только при "unknown" и его класс -- вход в retry-политику
# (cap'ы, lane и дедуп остаются в коде). Owner-класс Snap не может сделать
# retryable, а merge Snap не разрешает вовсе: dispatch producer'а лишь
# повторяет trusted producer, все merge-гейты остаются в merger'е.
PRODUCER_SNAP_CLASSES = ("retryable", "owner", "unknown")
PRODUCER_SNAP_MIN_CONFIDENCE = 0.4
PRODUCER_SNAP_TIMEOUT = 15.0
PRODUCER_SNAP_TEXT_LIMIT = 1000
# Имена env, значения которых не должны попасть ни в Snap-state, ни в audit.
_SECRET_NAME_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")

ProducerDecideFn = Callable[[dict[str, Any], list[dict[str, Any]]], Any]


def _mask_env_secrets(text: str) -> str:
    """Вырезать значения env-переменных с секретными именами.

    Имена (``SUBQ_API_KEY``, ``GH_TOKEN``...) не секретны и остаются; сами
    значения заменяются на ``***``. Это defense-in-depth: ни Snap-state, ни
    audit/лог не должны нести секрет, даже если он попал в текст ошибки.
    """
    out = str(text)
    for name, value in list(os.environ.items()):
        if not value or len(value) < 4:
            continue
        if any(marker in name.upper() for marker in _SECRET_NAME_MARKERS):
            out = out.replace(value, "***")
    return out


def _producer_failure_text(items: Mapping[str, dict[str, Any]]) -> str:
    """Безопасный текст статусов для Snap: context/state/description.

    ``target_url`` и прочие поля не передаются; значения env-секретов
    маскируются, длина ограничена. Пустой текст -- валидный state.
    """
    parts = []
    for context, item in sorted(items.items()):
        state = str(item.get("state") or "")
        description = str(item.get("description") or "")
        parts.append(f"{context} {state} {description}".strip())
    return _mask_env_secrets(" | ".join(parts))[:PRODUCER_SNAP_TEXT_LIMIT]


def _producer_failure_class_markers(
    items: Mapping[str, dict[str, Any]]
) -> str:
    """Детерминированный класс по маркерам: retryable | owner | unknown.

    Приоритет: структурированный суффикс ``[infra]``/``[content]`` в
    description (его пишет verify_pr._failure_description) -- ровно один раз
    и авторитетно. Если суффикса нет, работают текстовые маркеры.
    """
    for item in items.values():
        match = _PRODUCER_FAILURE_CLASS_SUFFIX_RE.search(
            str(item.get("description") or "")
        )
        if match:
            return "retryable" if match.group(1) == "infra" else "content"
    text = " ".join(
        f"{item.get('state') or ''} {item.get('description') or ''}"
        for item in items.values()
    ).casefold()
    if any(marker in text for marker in _PRODUCER_RETRYABLE_MARKERS):
        return "retryable"
    if any(marker in text for marker in _PRODUCER_OWNER_MARKERS):
        return "owner"
    return "unknown"


def _snap_model_name() -> str:
    """Имя модели Snap из ``models.snap`` конфига; "" если не читается.

    Никакого хардкода имени модели: единственный источник -- декларативный
    конфиг (``fah.config.yml`` ``models.snap.model``), который читает
    ``decision_model.resolve_config``.
    """
    try:
        import decision_model

        return str(decision_model.resolve_config().get("model") or "")
    except Exception:  # noqa: BLE001 - нет конфига = audit без имени модели
        return ""


def _default_decide() -> ProducerDecideFn | None:
    """Ленивый ``decide()`` из decision_model; None, если клиент недоступен."""
    try:
        import decision_model
    except Exception:  # noqa: BLE001 - нет клиента = deterministic fallback
        return None

    def decide(
        state: dict[str, Any], questions: list[dict[str, Any]]
    ) -> Any:
        return decision_model.decide(
            state, questions, timeout=PRODUCER_SNAP_TIMEOUT
        )

    return decide


def _producer_class_question() -> list[dict[str, Any]]:
    return [
        {
            "name": "producer_failure_class",
            "type": "choice",
            "instructions": (
                "Trusted producer (harness/verify, external/verify) оставил "
                "commit status failure на PR merge-контуре; текст статуса в "
                "state. Классифицируй причину: retryable = прогон безопасно "
                "повторить (таймаут, 429/5xx, сеть); owner = нужно действие "
                "владельца (права/токен, конфигурация, политика); unknown = "
                "по тексту причину определить нельзя."
            ),
            "criteria": list(PRODUCER_SNAP_CLASSES),
        }
    ]


def _snap_producer_failure_class(
    items: Mapping[str, dict[str, Any]],
    *,
    decide_fn: ProducerDecideFn | None = None,
    audit: dict[str, Any] | None = None,
) -> str | None:
    """Snap-класс producer-сбоя или None (недоступен/мусор/низкая confidence).

    Snap получает только маскированный текст статусов. Ответ принимается,
    лишь когда он объявленного класса и confidence не ниже порога; любой
    другой исход -- None, и вызывающий остаётся на детерминированном классе
    (fail-closed). Audit (без секретов): used/reason/model/class/confidence.
    """
    result: dict[str, Any] = {
        "used": False,
        "reason": "",
        "model": "",
        "class": "",
        "confidence": None,
    }
    try:
        if snap_kill_switch():
            result["reason"] = f"kill-switch {snap_priority.KILL_SWITCH_ENV}=0"
            return None
        decide = decide_fn if decide_fn is not None else _default_decide()
        if decide is None:
            result["reason"] = (
                "Snap-клиент недоступен (decision_model не загружен)"
            )
            return None
        result["model"] = _snap_model_name()
        state = {"status_text": _producer_failure_text(items)}
        answers = decide(state, _producer_class_question())
        if not isinstance(answers, Mapping):
            result["reason"] = "Snap вернул не объект answers"
            return None
        answer = answers.get("producer_failure_class")
        if not isinstance(answer, Mapping):
            result["reason"] = (
                "Snap не вернул ответ producer_failure_class"
            )
            return None
        if answer.get("type") != "choice":
            result["reason"] = (
                f"Snap answer type {str(answer.get('type'))[:40]!r}, "
                "ожидался choice"
            )
            return None
        choice = answer.get("choice")
        if choice not in PRODUCER_SNAP_CLASSES:
            result["reason"] = (
                f"Snap вернул неизвестный класс {str(choice)[:40]!r}"
            )
            return None
        confidence = answer.get("confidence")
        if isinstance(confidence, bool) or not isinstance(
            confidence, (int, float)
        ):
            result["reason"] = "Snap confidence не число"
            return None
        confidence = float(confidence)
        if not math.isfinite(confidence) or not 0.0 <= confidence <= 1.0:
            result["reason"] = "Snap confidence вне диапазона 0..1"
            return None
        if confidence < PRODUCER_SNAP_MIN_CONFIDENCE:
            result["reason"] = (
                f"Snap confidence {confidence:.2f} < порога "
                f"{PRODUCER_SNAP_MIN_CONFIDENCE:.2f}"
            )
            return None
        result.update(
            used=True,
            reason="Snap классифицировал producer-сбой",
            **{"class": str(choice)},
            confidence=confidence,
        )
        return str(choice)
    except Exception as exc:  # noqa: BLE001 - Snap не имеет права ронять train
        result["reason"] = _mask_env_secrets(
            f"Snap error {type(exc).__name__}: {str(exc)[:200]}"
        )
        return None
    finally:
        if result["used"]:
            print(
                "merge_train: snap producer-class "
                f"model={result['model'] or 'unknown'} "
                f"class={result['class']} "
                f"confidence={float(result['confidence']):.2f}",
                file=sys.stderr,
            )
        else:
            print(
                "merge_train: snap producer-class degraded: "
                f"{result['reason'] or 'unavailable'} -- "
                "детерминированный fallback",
                file=sys.stderr,
            )
        if audit is not None:
            audit.update(result)


def producer_failure_class(
    items: Mapping[str, dict[str, Any]],
    *,
    decide_fn: ProducerDecideFn | None = None,
    audit: dict[str, Any] | None = None,
) -> str:
    """Класс последнего producer-сбоя: retryable | owner | unknown.

    Детерминированные маркеры авторитетны: owner никогда не ретраится, и
    Snap не может это изменить (при firm-классе Snap не спрашивается).
    Для неоднозначного текста (unknown) Snap может уточнить класс: retryable
    открывает ОГРАНИЧЕННЫЙ повтор trusted producer'а (cap -- в retry-политике),
    owner/unknown повтора не дают. Недоступность/мусор Snap = прежний
    fail-closed unknown.
    """
    deterministic = _producer_failure_class_markers(items)
    if deterministic != "unknown":
        if audit is not None:
            audit.update(
                used=False,
                reason=(
                    "детерминированные маркеры дали firm-класс "
                    f"{deterministic}: Snap не спрашивается"
                ),
                model="",
                **{"class": ""},
                confidence=None,
            )
        return deterministic
    snap = _snap_producer_failure_class(
        items, decide_fn=decide_fn, audit=audit
    )
    if snap in ("retryable", "owner"):
        return snap
    return deterministic


def run_age_minutes(
    run: dict[str, Any], *, now: float | None = None
) -> float | None:
    """Возраст workflow run'а в минутах по created_at; None -- не читается."""
    raw = str(run.get("created_at") or "").strip()
    if not raw:
        return None
    try:
        created = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    current = time.time() if now is None else now
    return max(0.0, (current - created.timestamp()) / 60.0)


def latest_main_push_age_minutes(
    gh_read: Any, repository: str, *, now: float | None = None
) -> float | None:
    """Минуты с последнего push в default-ветку репозитория; None -- нет данных.

    Используется stale-failure redispatch'ем: producer-failure, posted ДО
    последнего обновления trusted-кода producer'а, мог быть вызван старым
    багом, который в main уже исправлен -- ограниченный повтор оправдан.
    """
    try:
        payload = gh_read.get(f"/repos/{repository}/commits?per_page=1")
    except Exception:  # noqa: BLE001 - нет данных = старое поведение
        return None
    commits = payload if isinstance(payload, list) else []
    if not commits:
        return None
    raw = str(
        (commits[0].get("commit") or {}).get("committer", {}).get("date") or ""
    ).strip()
    if not raw:
        return None
    try:
        pushed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    current = time.time() if now is None else now
    return max(0.0, (current - pushed.timestamp()) / 60.0)


def failure_posted_before_latest_main_push(
    history: list[dict[str, Any]],
    context: str,
    latest_main_push_age_minutes: float | None,
    *,
    now: float | None = None,
) -> bool | None:
    """True, если последний failure-статус context старше последнего push в main.

    Сравнение по timestamp'ам: дата failure-статуса против даты коммита.
    False = failure свежее push (повтор тем же кодом вряд ли поможет).
    None = недостаочно данных (нет дат) -- решение не принимать, старое
    поведение.

    Примечание: время push аппроксимируется committer.date tip-коммита main
    (PushEvent API недоступен read-клиенту без дополнительных scope).
    Ребейз/бэкпорт старых коммитов в main даёт завышенный возраст -- ошибка
    в консервативную сторону (пропуск ретрая), не в опасную.
    """
    if latest_main_push_age_minutes is None:
        return None
    latest = latest_status_items(history).get(context)
    if not latest:
        return None
    raw = str(latest.get("updated_at") or "").strip()
    if not raw:
        return None
    try:
        posted = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    current = time.time() if now is None else now
    failure_age_minutes = max(0.0, (current - posted.timestamp()) / 60.0)
    return failure_age_minutes > latest_main_push_age_minutes



def required_status_contexts(
    gh_read: Any,
    policy: mdm.ChannelPolicy,
    cache: dict[tuple[str, str], tuple[str, ...] | None],
    *,
    protection_gh: Any | None = None,
) -> tuple[str, ...] | None:
    """Required status contexts из live branch protection (кэш на прогон).

    404 = ветка без protection -> пусто; 403/прочие ошибки = неизвестно
    (None), тогда используется declared mapping. Native check names тоже
    попадают в contexts, но producer-гейт берёт только
    ``PRODUCER_STATUS_NAMES``.

    ``protection_gh`` -- read-only App-клиент с administration: read
    (``PROTECTION_TOKEN``). ``GITHUB_TOKEN`` administration не имеет никогда,
    поэтому без этого клиента 403 -- ожидаемый R3-случай (declared mapping
    или fail-closed skip), а не повод выдумывать required statuses. Клиент
    используется ТОЛЬКО для этого GET'а: остальные чтения остаются на
    ``gh_read``.
    """
    key = (policy.repository, policy.base_ref)
    if key in cache:
        return cache[key]
    quoted = urllib.parse.quote(policy.base_ref, safe="")
    contexts: tuple[str, ...] | None
    client = protection_gh if protection_gh is not None else gh_read
    try:
        data = client.get(
            f"/repos/{policy.repository}/branches/{quoted}"
            "/protection/required_status_checks"
        )
    except GitHubError as exc:
        if exc.status == 404:
            contexts = ()
        elif exc.status in (401, 403):
            contexts = None
        else:
            raise
    else:
        if isinstance(data, dict):
            # ``contexts`` -- legacy-поле, ``checks`` -- новое (context+app_id).
            # Учитываем оба: protection может отдавать только checks.
            raw: list[Any] = list(data.get("contexts") or [])
            for check in data.get("checks") or []:
                if isinstance(check, dict):
                    raw.append(check.get("context"))
            seen: list[str] = []
            for item in raw:
                if isinstance(item, str) and item and item not in seen:
                    seen.append(item)
            contexts = tuple(seen)
        else:
            contexts = None
    cache[key] = contexts
    return contexts


def latest_status_contexts(
    gh_read: Any, repository: str, head_sha: str
) -> dict[str, str]:
    """Последний state каждого commit-status context на exact SHA."""
    data = gh_read.get(
        f"/repos/{repository}/commits/{head_sha}/statuses?per_page=100"
    ) or []
    if not isinstance(data, list):
        raise MergeTrainError("GitHub вернул неожиданный payload commit statuses")
    latest: dict[str, str] = {}
    for item in data:  # API отдаёт новые первыми
        if not isinstance(item, dict):
            continue
        context = str(item.get("context") or "")
        if context and context not in latest:
            latest[context] = str(item.get("state") or "")
    return latest


def active_producer_run(
    gh_read: Any, spec: ProducerSpec, policy: mdm.ChannelPolicy, head_sha: str
) -> dict[str, Any] | None:
    """Активный run producer'а, который можно привязать к этому PR/SHA.

    Producer диспатчится в main (как verify-pr), поэтому run.head_sha там --
    SHA main, а не head PR. Точная привязка возможна только когда run
    запущен на ветке PR (head_branch/head_sha); иначе pending-статус на PR
    остаётся главным идемпотентным признаком. Ошибка API не глотается:
    вызывающий обязан перейти в fail-closed skip, а не диспатчить повторно.
    """
    runs, _ = list_workflow_runs(
        gh_read, spec.repository, spec.workflow, max_runs=20
    )
    for run in runs:
        if str(run.get("status") or "") not in ACTIVE_STATUSES:
            continue
        if str(run.get("head_sha") or "") == head_sha:
            return run
        if str(run.get("head_branch") or "") == policy.head_ref:
            return run
    return None


def attempt_cap_allows_stale_failure(
    retry: "RetryPolicy", attempts: int
) -> bool:
    """Stale-ретрай producer-failure укладывается в общий producer-cap."""
    return attempts < retry.max_producer_attempts


def _status_verdict(
    states: dict[str, str],
    source: str,
    *,
    spec: ProducerSpec | None,
    needed: tuple[str, ...],
) -> ProducerState | None:
    """Классифицировать commit-statuses: failure/pending/unknown или None.

    Ready допускается только когда каждый required context ровно ``success``
    (или отсутствует -- тогда решает producer-dispatch ветка). Любое
    непустое неизвестное состояние (включая пустое) блокирует.
    """
    failing = [c for c, state in states.items() if state in ("failure", "error")]
    if failing:
        return ProducerState(
            kind="failure",
            reason=f"{source}: {', '.join(failing)} = failure",
            spec=spec,
            required=needed,
            statuses=states,
        )
    blocked = [
        c
        for c, state in states.items()
        if state not in ("success", "missing") and state not in ("failure", "error")
    ]
    if blocked:
        detail = ", ".join(f"{c}={states[c] or 'unknown'}" for c in blocked)
        return ProducerState(
            kind="pending",
            reason=f"{source}: {detail}",
            spec=spec,
            required=needed,
            statuses=states,
        )
    return None


def producer_state(
    gh_read: Any,
    policy: mdm.ChannelPolicy,
    head_sha: str,
    *,
    protection_cache: dict[tuple[str, str], tuple[str, ...] | None],
    protection_gh: Any | None = None,
    retry: RetryPolicy | None = None,
) -> ProducerState:
    """Проверить required producer-statuses на exact head SHA.

    Источник required contexts -- live branch protection (читается
    ``protection_gh``, если он есть); если она недоступна (401/403),
    используется declared mapping, а без mapping -- честный fail-closed skip.
    Pending/failure/неизвестное состояние блокируют, missing при известном
    mapping требует dispatch producer'а. Ошибка API runs/statuses тоже даёт
    skip, а не повторный dispatch.

    PR-M1: ``failure_retryable`` ([infra]/timeout/429 по тексту статуса) и
    ``stale_pending`` (active run старше TTL) разрешают ограниченный повтор по
    ``HARNESS_MAX_PRODUCER_ATTEMPTS``; счётчик attempts -- distinct target_url
    статусов exact SHA, поэтому переживает тики. Бюджет попыток -- per exact
    head SHA в окне ``HARNESS_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES``: новый head
    начинает бюджет заново, а исчерпание на прежнем head перестаёт
    блокировать dispatch после cooldown (deferred, не терминальная смерть).
    """
    retry = retry or RetryPolicy()
    spec = producer_spec(policy.repository)
    contexts = required_status_contexts(
        gh_read, policy, protection_cache, protection_gh=protection_gh
    )
    if contexts is None:
        if spec is None:
            return ProducerState(
                kind="no_mapping",
                reason=(
                    "branch protection недоступна (401/403), а declared "
                    f"producer mapping для {policy.repository} отсутствует -- "
                    "required statuses неизвестны, dispatch запрещён"
                ),
            )
        contexts = spec.produced_statuses
        source = "producer-declared (branch protection unavailable)"
    else:
        source = "branch protection"
    needed = tuple(context for context in contexts if context in PRODUCER_STATUS_NAMES)
    if not needed:
        return ProducerState(
            kind="ready",
            reason=f"required producer-statuses нет ({source})",
            spec=spec,
        )
    try:
        history = status_history(gh_read, policy.repository, head_sha)
    except (GitHubError, MergeTrainError) as exc:
        return ProducerState(
            kind="unknown",
            reason=f"commit statuses недоступны: {exc}",
            spec=spec,
            required=needed,
        )
    latest_items = latest_status_items(history)
    statuses = latest_status_contexts_from(history)
    # Бюджет попыток -- per exact head SHA (history уже этого SHA): в окне
    # cooldown'а считаются только попытки этого head, поэтому новый head
    # (push/пересборка ветки) получает свежий бюджет, а исчерпание на
    # старом head перестаёт блокировать dispatch после cooldown.
    window_attempts, attempt_age_minutes = producer_attempt_window(
        history,
        needed,
        cooldown_minutes=retry.producer_attempts_cooldown_minutes,
    )
    states = {context: statuses.get(context, "missing") for context in needed}
    verdict = _status_verdict(states, source, spec=spec, needed=needed)
    if verdict is not None:
        kind = verdict.kind
        reason = verdict.reason
        failure_class = ""
        snap_audit: dict[str, Any] = {}
        if kind == "failure":
            failure_class = producer_failure_class(
                {
                    context: latest_items[context]
                    for context in verdict.statuses
                    if context in latest_items
                },
                audit=snap_audit,
            )
            if failure_class == "retryable":
                kind = "failure_retryable"
        if kind == "failure":
            failure_class = producer_failure_class(
                {
                    context: latest_items[context]
                    for context in verdict.statuses
                    if context in latest_items
                },
                audit=snap_audit,
            )
            if failure_class == "retryable":
                kind = "failure_retryable"
        if kind == "failure" and failure_class == "unknown" and spec is not None:
            # Stale-failure redispatch (T133(3)): producer-failure, posted ДО
            # последнего push в main producer-репо, мог быть вызван старым
            # trusted-кодом; ограниченный повтор (cap) оправдан. Контракт
            # fail-closed: stale-ретрай получает ТОЛЬКО unknown-класс
            # ("check result invalid" и пр. -- детерминированных маркеров нет);
            # content/owner не ретраятся никогда, retryable уже обработан
            # выше. Ретрай возможен ТОЛЬКО когда failure-статус КАЖДОГО
            # failing-контекста posted до последнего push (свежий сбой любого
            # гейта = новый код уже падает, повтор не оправдан). Исходный
            # класс сохраняется (stale-флаг отдельный) -- наблюдаемость не
            # искажается.
            failing_contexts = [
                context
                for context, state in verdict.statuses.items()
                if state in ("failure", "error")
            ]
            push_age = latest_main_push_age_minutes(gh_read, spec.repository)
            posted_before = bool(failing_contexts) and push_age is not None
            for context in failing_contexts:
                if not failure_posted_before_latest_main_push(
                    history, context, push_age
                ):
                    posted_before = False
                    break
            if posted_before and attempt_cap_allows_stale_failure(retry, window_attempts):
                kind = "failure_retryable"
                reason = (
                    f"{reason}; producer failure posted до последнего push "
                    f"в main {spec.repository} (новый trusted-код) -- "
                    "ограниченный stale-ретрай"
                )
                snap_audit["stale_redispatch"] = True
        if kind == "pending" and spec is not None:
            # Pending мог зависнуть: active run старше TTL -- кандидат на
            # повтор, а не вечное ожидание.
            try:
                active = active_producer_run(gh_read, spec, policy, head_sha)
            except (GitHubError, MergeTrainError):
                active = None
            if active is not None:
                age_minutes = run_age_minutes(active)
                ttl = retry.producer_pending_ttl_minutes
                if ttl > 0 and age_minutes is not None and age_minutes >= ttl:
                    kind = "stale_pending"
                    reason = (
                        f"{reason}; producer run {_run_int_id(active)} active "
                        f"{age_minutes:.0f} мин >= TTL {ttl:g} мин"
                    )
        return ProducerState(
            kind=kind,
            reason=reason,
            spec=verdict.spec,
            required=verdict.required,
            statuses=verdict.statuses,
            attempts=window_attempts,
            attempt_age_minutes=attempt_age_minutes,
            failure_class=failure_class,
            snap=snap_audit,
        )
    missing = [c for c, state in states.items() if state == "missing"]
    if missing:
        if spec is None:
            return ProducerState(
                kind="no_mapping",
                reason=(
                    f"{source}: required status {', '.join(missing)} отсутствует, "
                    f"producer для {policy.repository} неизвестен"
                ),
                required=needed,
                statuses=states,
            )
        unproduced = [c for c in missing if c not in spec.produced_statuses]
        if unproduced:
            return ProducerState(
                kind="no_mapping",
                reason=(
                    f"{source}: {', '.join(unproduced)} не производится "
                    f"mapping'ом {spec.workflow}"
                ),
                spec=spec,
                required=needed,
                statuses=states,
            )
        try:
            active = active_producer_run(gh_read, spec, policy, head_sha)
        except (GitHubError, MergeTrainError) as exc:
            return ProducerState(
                kind="unknown",
                reason=(
                    "producer runs недоступны -- повторный dispatch запрещён: "
                    f"{exc}"
                ),
                spec=spec,
                required=needed,
                statuses=states,
            )
        if active is not None:
            age_minutes = run_age_minutes(active)
            ttl = retry.producer_pending_ttl_minutes
            if (
                ttl > 0
                and age_minutes is not None
                and age_minutes >= ttl
            ):
                # Pending завис: run старше TTL, статус не обновился. Повтор
                # разрешён только пока не исчерпан producer-attempt cap.
                return ProducerState(
                    kind="stale_pending",
                    reason=(
                        f"producer run {_run_int_id(active)} active "
                        f"{age_minutes:.0f} мин >= TTL {ttl:g} мин"
                    ),
                    spec=spec,
                    required=needed,
                    statuses=states,
                    attempts=window_attempts,
                    attempt_age_minutes=attempt_age_minutes,
                )
            return ProducerState(
                kind="pending",
                reason=(
                    f"producer run {_run_int_id(active)} уже active "
                    f"({active.get('status')})"
                ),
                spec=spec,
                required=needed,
                statuses=states,
                attempts=window_attempts,
                attempt_age_minutes=attempt_age_minutes,
            )
        # R2: run producer'а мог стартовать на main и ещё не поставить pending
        # в первом снимке статусов; перед повторным dispatch перечитываем
        # статусы на exact SHA.
        try:
            fresh = latest_status_contexts(gh_read, policy.repository, head_sha)
        except (GitHubError, MergeTrainError) as exc:
            return ProducerState(
                kind="unknown",
                reason=(
                    "повторная проверка commit statuses недоступна -- "
                    f"dispatch запрещён: {exc}"
                ),
                spec=spec,
                required=needed,
                statuses=states,
            )
        fresh_states = {context: fresh.get(context, "missing") for context in needed}
        if fresh_states != states:
            verdict = _status_verdict(
                fresh_states, source + " (recheck)", spec=spec, needed=needed
            )
            if verdict is not None:
                return replace(
                    verdict,
                    attempts=window_attempts,
                    attempt_age_minutes=attempt_age_minutes,
                )
            if all(state == "success" for state in fresh_states.values()):
                return ProducerState(
                    kind="ready",
                    reason=(
                        f"{source}: {', '.join(needed)} success "
                        "(появились между снимками)"
                    ),
                    spec=spec,
                    required=needed,
                    statuses=fresh_states,
                    attempts=window_attempts,
                    attempt_age_minutes=attempt_age_minutes,
                )
            states = fresh_states
        still_missing = [c for c, state in states.items() if state == "missing"]
        return ProducerState(
            kind="missing",
            reason=(
                f"{source}: {', '.join(still_missing)} отсутствует -- нужен dispatch "
                f"{spec.workflow}"
            ),
            spec=spec,
            required=needed,
            statuses=states,
            attempts=window_attempts,
            attempt_age_minutes=attempt_age_minutes,
        )
    return ProducerState(
        kind="ready",
        reason=f"{source}: {', '.join(needed)} success",
        spec=spec,
        required=needed,
        statuses=states,
    )


# ----------------------------------------------------------------- decision
@dataclass
class Decision:
    channel_id: str
    action: str  # dispatch_merger | dispatch_producer | rerun_native | skip
    reason: str
    repository: str = ""
    pr: int = 0
    head_sha: str = ""
    dispatch_ref: str = ""
    policy_ref: str = ""
    producer: ProducerState | None = None
    # Терминальное состояние: повтор цикла ничего не изменит (PR merged/
    # закрыт, pause, SHA только что обработан merger'ом). Не терминальные
    # решения включают ограниченный self-retry train'а (см. run_train).
    terminal: bool = False
    # PR-M1: аудит retry-решения -- (channel, pr, sha, stage, attempt, cap,
    # class, action) пишется строкой в лог и попадает в план.
    stage: str = ""
    attempt: int = 0
    cap: int = 0
    retry_class: str = ""
    backoff: float = 0.0
    # Native rerun: workflow run из details_url check run'а.
    rerun_run_id: int = 0
    rerun_check: str = ""
    # Merger диспатчится не для merge, а чтобы эмитнуть review-fix spec
    # (meta-review reject): merge по-прежнему запрещён.
    review_fix: bool = False

    @property
    def dispatch(self) -> bool:
        """True, когда диспатчится merger (обратная совместимость плана)."""
        return self.action == "dispatch_merger"

    @property
    def dispatches(self) -> bool:
        return self.action in (
            "dispatch_merger",
            "dispatch_producer",
            "rerun_native",
        )

    def as_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "channel_id": self.channel_id,
            "action": self.action,
            "reason": self.reason,
            "repository": self.repository,
            "pr": self.pr,
            "head_sha": self.head_sha,
            "dispatch_ref": self.dispatch_ref,
            "policy_ref": self.policy_ref,
        }
        if self.review_fix:
            data["review_fix"] = True
        if self.stage:
            data["retry"] = {
                "stage": self.stage,
                "attempt": self.attempt,
                "cap": self.cap,
                "class": self.retry_class,
                "backoff_seconds": self.backoff,
            }
        if self.rerun_run_id:
            data["rerun"] = {
                "run_id": self.rerun_run_id,
                "check": self.rerun_check,
            }
        if self.producer is not None:
            data["producer"] = {
                "kind": self.producer.kind,
                "reason": self.producer.reason,
                "workflow": (
                    self.producer.spec.workflow
                    if self.producer.spec is not None
                    else None
                ),
                "required": list(self.producer.required),
                "statuses": dict(self.producer.statuses),
            }
            if self.producer.snap:
                # Audit Snap-классификации: только used/reason/model/class/
                # confidence, без текста статусов и секретов.
                data["producer"]["snap"] = dict(self.producer.snap)
        return data


def _skip(
    policy: mdm.ChannelPolicy,
    reason: str,
    head_sha: str = "",
    *,
    producer: ProducerState | None = None,
    terminal: bool = False,
    stage: str = "",
    attempt: int = 0,
    cap: int = 0,
    retry_class: str = "",
    backoff: float = 0.0,
) -> Decision:
    return Decision(
        channel_id=policy.channel_id,
        action="skip",
        reason=reason,
        repository=policy.repository,
        pr=policy.pr,
        head_sha=head_sha,
        producer=producer,
        terminal=terminal,
        stage=stage,
        attempt=attempt,
        cap=cap,
        retry_class=retry_class,
        backoff=backoff,
    )


_RUN_URL_RE = re.compile(r"/actions/runs/(\d+)")


def review_fix_settings(
    env: Mapping[str, str] | None = None,
    *,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    """Гейты review-fix ledger: конфиг (fah.config.yml: review_fix) -> env.

    Стиль ``merge.retry``: в конфиге только имена env-переменных и дефолты;
    значения задаются repository variables в workflow или остаются дефолтом.
    Мусорное значение не роняет train -- действует безопасный дефолт
    (active/done-наборы вычищаются от незнакомых состояний, TTL cap'ится).
    """
    source: Mapping[str, str] = os.environ if env is None else env
    config_path_obj = CONFIG_PATH if config_path is None else Path(config_path)
    try:
        doc = yaml.safe_load(_read_config_text(config_path_obj))
    except FileNotFoundError:
        doc = {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
        print(
            f"merge_train: WARNING {config_path_obj}: {exc} -- review_fix "
            "гейты используют встроенные дефолты",
            file=sys.stderr,
        )
        doc = {}
    section = doc.get("review_fix") if isinstance(doc, dict) else None
    config: dict[str, Any] = dict(section) if isinstance(section, dict) else {}

    def _name_setting(name: str, default: str) -> str:
        raw = _setting_raw(source, config, name)
        if raw is None:
            return default
        text = str(raw).strip()
        return text or default

    def _states_setting(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
        raw = _setting_raw(source, config, name)
        if raw is None:
            return default
        items = raw if isinstance(raw, (list, tuple)) else str(raw).split(",")
        cleaned = tuple(
            dict.fromkeys(
                str(item).strip().lower()
                for item in items
                if str(item).strip()
            )
        )
        return cleaned or default

    ttl = min(
        _float_setting(
            source,
            config,
            REVIEW_FIX_ACTIVE_TTL_ENV,
            DEFAULT_REVIEW_FIX_ACTIVE_TTL_MINUTES,
        ),
        MAX_REVIEW_FIX_ACTIVE_TTL_MINUTES,
    )
    return {
        "marker": _name_setting(REVIEW_FIX_MARKER_ENV, DEFAULT_REVIEW_FIX_MARKER),
        "active_states": _states_setting(
            REVIEW_FIX_ACTIVE_STATES_ENV, DEFAULT_REVIEW_FIX_ACTIVE_STATES
        ),
        "done_states": _states_setting(
            REVIEW_FIX_DONE_STATES_ENV, DEFAULT_REVIEW_FIX_DONE_STATES
        ),
        "active_ttl_minutes": ttl,
        "rebuild_fresh_minutes": min(
            _float_setting(
                source,
                config,
                REVIEW_FIX_REBUILD_FRESH_ENV,
                DEFAULT_REVIEW_FIX_REBUILD_FRESH_MINUTES,
            ),
            MAX_REVIEW_FIX_REBUILD_FRESH_MINUTES,
        ),
    }


def review_fix_ledger_state(
    gh_read: Any,
    policy: mdm.ChannelPolicy,
    head_sha: str,
    *,
    settings: Mapping[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """{active, done, reason} по ledger-комментарию review-fix в PR.

    Единственный GET ``/repos/{repo}/issues/{pr}/comments``: берётся
    последний комментарий с маркером, из него -- JSON ``{runs: [...]}``
    (формат fah-core scripts/dispatch.py: review_fix_comment_body).
    ``active`` -- есть запись текущего head в не-терминальном состоянии
    (active_states) с неистёкшим TTL; ``done`` -- прогон на этом head
    завершился (done_states). Ошибка чтения/битый JSON = fail-closed
    (active=True, merge отложен до чистого чтения), поэтому потерянный
    done не даёт смержить head под живым прогоном.
    """
    cfg = dict(settings) if settings is not None else review_fix_settings()
    marker = str(cfg.get("marker") or "")
    active_states = {
        str(state).strip().lower()
        for state in (cfg.get("active_states") or ())
        if str(state).strip()
    }
    done_states = {
        str(state).strip().lower()
        for state in (cfg.get("done_states") or ())
        if str(state).strip()
    }
    ttl_minutes = float(cfg.get("active_ttl_minutes") or 0.0)
    result: dict[str, Any] = {
        "active": False,
        "done": False,
        "reason": "",
    }
    if not marker or not head_sha or not active_states:
        return result
    try:
        comments = gh_read.get(
            f"/repos/{policy.repository}/issues/{policy.pr}/comments"
        )
    except Exception as exc:  # noqa: BLE001 -- fail-closed на любом сбое чтения
        result["active"] = True
        result["reason"] = (
            f"review-fix ledger не прочитан ({type(exc).__name__}) -- "
            "merge отложен (fail-closed)"
        )
        return result
    if not isinstance(comments, list):
        result["active"] = True
        result["reason"] = (
            "review-fix ledger: неожиданный ответ API -- merge отложен"
        )
        return result
    ledger_comment = None
    for comment in reversed(comments):
        if not isinstance(comment, dict):
            continue
        if marker in str(comment.get("body") or ""):
            ledger_comment = comment
            break
    if ledger_comment is None:
        return result
    body = str(ledger_comment.get("body") or "")
    payload_text = body.split(marker, 1)[1]
    match = re.search(r"```json\s*(.*?)\s*```", payload_text, re.DOTALL)
    json_text = match.group(1) if match else payload_text
    start, end = json_text.find("{"), json_text.rfind("}")
    if start < 0 or end <= start:
        result["active"] = True
        result["reason"] = (
            "review-fix ledger: битый JSON-блок -- merge отложен (fail-closed)"
        )
        return result
    if (
        len(body.encode("utf-8", "replace")) > MAX_REVIEW_FIX_LEDGER_BYTES
        or end - start + 1 > MAX_REVIEW_FIX_LEDGER_BYTES
    ):
        result["active"] = True
        result["reason"] = (
            "review-fix ledger: JSON-блок слишком большой -- merge отложен "
            "(fail-closed)"
        )
        return result
    try:
        data = json.loads(json_text[start : end + 1])
    except (ValueError, RecursionError):
        result["active"] = True
        result["reason"] = (
            "review-fix ledger: битый JSON-блок -- merge отложен (fail-closed)"
        )
        return result
    if not isinstance(data, dict) or not isinstance(data.get("runs"), list):
        result["active"] = True
        result["reason"] = (
            "review-fix ledger: неожиданная структура -- merge отложен (fail-closed)"
        )
        return result
    current = time.time() if now is None else now
    head_done = False
    for item in data["runs"]:
        if not isinstance(item, dict):
            continue
        if str(item.get("head_sha") or "") != head_sha:
            continue
        state = str(item.get("state") or "").strip().lower()
        if state in done_states:
            head_done = True
            continue
        if state not in active_states:
            continue
        raw_at = str(item.get("at") or "")[:REVIEW_FIX_MAX_AT_LENGTH]
        age_minutes: float | None = None
        if raw_at:
            try:
                stamp = datetime.fromisoformat(raw_at.replace("Z", "+00:00"))
                age_minutes = max(0.0, (current - stamp.timestamp()) / 60.0)
            except ValueError:
                age_minutes = None
        if age_minutes is not None and age_minutes > ttl_minutes:
            # TTL fallback: запись launched старше окна -- прогон считается
            # завершённым (потерянный done не запирает очередь навсегда).
            continue
        result["active"] = True
        age_note = (
            f"возраст {age_minutes:.0f}m"
            if age_minutes is not None
            else "возраст неизвестен"
        )
        result["reason"] = (
            f"review-fix прогон на этом head активен (state={state or '?'}, "
            f"{age_note}) -- merge/dispatch отложен до завершения"
        )
        return result
    if head_done:
        result["done"] = True
        result["reason"] = (
            "review-fix прогон на этом head завершён; train повторит действие"
        )
    return result


def review_fix_commit_is_fresh(
    gh_read: Any,
    repository: str,
    head_sha: str,
    *,
    window_minutes: float,
    now: float | None = None,
) -> bool | None:
    """True, если committer date head-коммита моложе окна (минут).

    None -- дата не читается: отсутствие даты не даёт права блокировать
    dispatch, решение о пропуске принимает вызывающий гейт.
    """
    if window_minutes <= 0 or not head_sha:
        return None
    try:
        data = gh_read.get(f"/repos/{repository}/commits/{head_sha}")
    except Exception:  # noqa: BLE001 -- гейт best-effort, решает workflow
        return None
    commit = (data or {}).get("commit") if isinstance(data, dict) else None
    committer = (commit or {}).get("committer") if isinstance(commit, dict) else None
    raw = str((committer or {}).get("date") or "").strip()
    if not raw:
        return None
    try:
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    current = time.time() if now is None else now
    age_minutes = max(0.0, (current - stamp.timestamp()) / 60.0)
    return age_minutes <= window_minutes


def workflow_run_id(run: dict[str, Any]) -> int:
    """Workflow run id из details_url check run'а (0 -- не распознан)."""
    match = _RUN_URL_RE.search(str(run.get("details_url") or ""))
    return int(match.group(1)) if match is not None else 0


def native_rerun_candidate(
    gh_read: Any,
    policy: mdm.ChannelPolicy,
    head_sha: str,
    retry: RetryPolicy,
) -> dict[str, Any] | None:
    """Последний native check с retryable conclusion и его workflow run.

    Возвращает ``{check, run_id, attempt, conclusion}`` только для
    conclusion'ов из ``HARNESS_NATIVE_RETRYABLE_CONCLUSIONS`` (default
    cancelled/timed_out/startup_failure). ``failure`` не ретраится никогда;
    нечитаемый run -- тоже отказ (fail-closed), а не слепой rerun.
    """
    for name in policy.native_checks:
        runs = [
            run
            for run in mdm.list_check_runs(
                gh_read, policy.repository, head_sha, name
            )
            if str(run.get("name") or "") == name
            and str(run.get("head_sha") or "") == head_sha
        ]
        if not runs:
            continue
        latest = max(runs, key=mdm._run_id)
        if str(latest.get("status") or "") != "completed":
            continue
        conclusion = str(latest.get("conclusion") or "")
        if conclusion not in retry.native_retryable_conclusions:
            continue
        run_id = workflow_run_id(latest)
        if run_id <= 0:
            continue
        try:
            run = (
                gh_read.get(f"/repos/{policy.repository}/actions/runs/{run_id}")
                or {}
            )
        except GitHubError:
            continue
        if not isinstance(run, dict):
            continue
        attempt = _result_int(run, "run_attempt") or 1
        return {
            "check": name,
            "run_id": run_id,
            "attempt": attempt,
            "conclusion": conclusion,
        }
    return None


def evaluate_channel(
    gh_read: Any,
    policy: mdm.ChannelPolicy,
    *,
    reviewer_app_id: int,
    manage_app_id: int,
    pause_value: str | None,
    history: RunHistory,
    retry: RetryPolicy | None = None,
    max_unavailable_retries: int | None = None,
    exclude_head_sha: str = "",
    protection_cache: dict[tuple[str, str], tuple[str, ...] | None] | None = None,
    pause_fallback_gh: Any | None = None,
    allow_unverified_pause: bool = False,
    protection_gh: Any | None = None,
) -> Decision:
    """Решить, готов ли канал; ничего не мутирует.

    PR-M1: повторы ограничены декларативной ``RetryPolicy``, счётчик попыток
    -- per (channel, pr, exact head SHA, stage) из DispatchRecord. Cached
    reject не ретраится для merge, но даёт ровно один dispatch merger'а на
    SHA для review-fix spec (дедуп -- по истории); детерминированный native
    failure не ретраится никогда;
    ``max_unavailable_retries`` -- легаси alias общего merger-attempt cap'а.
    """
    retry = retry or RetryPolicy()
    if max_unavailable_retries is not None:
        retry = replace(retry, max_merger_attempts=max_unavailable_retries)
    try:
        pr = mdm.get_pr(gh_read, policy)
    except (mdm.ManualDevMergeError, GitHubError) as exc:
        return _skip(policy, f"PR недоступен: {exc}")
    if pr.get("merged") or pr.get("merged_at"):
        return _skip(policy, "PR уже merged", terminal=True)
    state = str(pr.get("state") or "")
    if state != "open":
        return _skip(
            policy, f"PR не open (state={state or 'missing'})", terminal=True
        )
    head_sha = str((pr.get("head") or {}).get("sha") or "")
    if not mdm.SHA_RE.fullmatch(head_sha):
        return _skip(
            policy, "у PR нет exact 40-символьного head SHA", terminal=True
        )
    if exclude_head_sha and head_sha == exclude_head_sha:
        return _skip(
            policy,
            f"workflow_run event: SHA {head_sha[:12]} только что обработан merger'ом",
            head_sha,
            terminal=True,
        )

    # Unconfirmed-лейбл на PR (merge-failure issue ещё не разобран): канал
    # снимается с очереди НЕ терминально -- ни merge, ни review-fix, ни
    # producer-dispatch; после снятия лейбла train оценит PR заново.
    label = mdm.pr_unconfirmed_label(prefix="merge_train")
    labeled = mdm.pr_has_unconfirmed_label(pr, label)
    if labeled is None:
        return _skip(
            policy,
            "labels PR не распознаны -- merge отложен (fail-closed)",
            head_sha,
        )
    if labeled:
        return _skip(
            policy,
            f"PR помечен {label}: merge отложен до снятия (unconfirmed issue)",
            head_sha,
        )

    try:
        mdm.validate_pr(pr, policy, head_sha, allow_blocked=True)
        mdm.validate_pr_context(pr, policy)
    except mdm.ManualDevMergeError as exc:
        return _skip(policy, str(exc), head_sha)

    if pause_value is not None:
        try:
            paused, pause_source = mdm.pause_state(
                gh_read,
                policy,
                explicit_value=pause_value,
                fallback_gh=pause_fallback_gh,
            )
        except mdm.PauseUnknownError as exc:
            if not allow_unverified_pause:
                return _skip(
                    policy,
                    f"pause state неизвестен: {exc}",
                    head_sha,
                    terminal=True,
                )
            # Train -- планировщик, не гейт: target-переменную не может прочитать
            # ни GITHUB_TOKEN, ни App-токен с ограниченными permissions (403).
            # Единственная точка с нужным токеном -- сам merger, и он проверяет
            # pause fail-closed перед merge. Поэтому здесь -- предупреждение,
            # а не блокировка всей очереди.
            print(
                "merge_train: WARNING target pause неизвестен "
                f"({exc}); dispatch разрешён, merger перепроверит pause",
                file=sys.stderr,
            )
            paused, pause_source = False, "unverified (merger re-checks)"
        except mdm.ManualDevMergeError as exc:
            return _skip(
                policy,
                f"pause state неизвестен: {exc}",
                head_sha,
                terminal=True,
            )
        if paused:
            return _skip(
                policy,
                f"HARNESS_PAUSED=true ({pause_source})",
                head_sha,
                terminal=True,
            )

    try:
        entries = mdm.get_pr_files(gh_read, policy, pr)
        names = mdm.check_file_entries(
            entries, gh=gh_read, policy=policy, head_sha=head_sha
        )
        mdm.check_path_policy(names, policy)
    except mdm.ManualDevMergeError as exc:
        return _skip(policy, f"files/paths: {exc}", head_sha)

    try:
        mdm.native_check_verdict(
            gh_read,
            policy,
            head_sha,
            reviewer_app_id=reviewer_app_id,
            manage_app_id=manage_app_id,
        )
    except mdm.ManualDevMergeError as exc:
        rerun = native_rerun_candidate(gh_read, policy, head_sha, retry)
        if rerun is None:
            return _skip(policy, f"native checks: {exc}", head_sha)
        attempt = int(rerun["attempt"])
        cap = retry.max_native_reruns
        retry_class = str(rerun["conclusion"])
        if attempt > cap:
            log_retry_decision(
                channel_id=policy.channel_id,
                pr=policy.pr,
                head_sha=head_sha,
                stage=STAGE_NATIVE,
                attempt=attempt,
                cap=cap,
                retry_class=retry_class,
                action="stop",
            )
            return _skip(
                policy,
                f"native checks: {exc}; native rerun cap исчерпан "
                f"(run attempt {attempt} > {cap})",
                head_sha,
                terminal=True,
                stage=STAGE_NATIVE,
                attempt=attempt,
                cap=cap,
                retry_class=retry_class,
            )
        log_retry_decision(
            channel_id=policy.channel_id,
            pr=policy.pr,
            head_sha=head_sha,
            stage=STAGE_NATIVE,
            attempt=attempt,
            cap=cap,
            retry_class=retry_class,
            action="rerun",
        )
        return Decision(
            channel_id=policy.channel_id,
            action="rerun_native",
            reason=(
                f"native check {rerun['check']!r} {retry_class}: "
                f"rerun-failed-jobs run {rerun['run_id']} "
                f"(attempt {attempt} <= {cap})"
            ),
            repository=policy.repository,
            pr=policy.pr,
            head_sha=head_sha,
            rerun_run_id=int(rerun["run_id"]),
            rerun_check=str(rerun["check"]),
            stage=STAGE_NATIVE,
            attempt=attempt,
            cap=cap,
            retry_class=retry_class,
        )

    review = classify_meta_review(gh_read, policy, head_sha, reviewer_app_id)
    stage = ""
    attempt = 0
    cap = 0
    retry_class = ""
    backoff = 0.0
    review_fix_retry = False
    if review.kind == "reject":
        # Reject терминален для MERGE, но не для review-fix: merger --
        # единственный эмиттер repository_dispatch ``review-fix`` в fah-core,
        # поэтому без его прогона замечания reviewer'а не попадают в работу.
        # Ровно один dispatch merger'а на (channel, pr, exact SHA): повторный
        # тик того же SHA дедуплицируется историей DispatchRecord (ядро тоже
        # дедуплицирует сигнал по head SHA), новый SHA считается с нуля.
        # Merger остаётся fail-closed: на cached reject он не мержит, только
        # формирует review-fix spec и завершается failure.
        prior = [
            record
            for record in history.for_sha(head_sha)
            if (not record.channel_id or record.channel_id == policy.channel_id)
            and (not record.pr or record.pr == policy.pr)
        ]
        latest = max(prior, key=lambda record: record.run_id) if prior else None
        reject_seen = any(record.review_class == "reject" for record in prior)
        retryable_failure = (
            latest is not None
            and latest.conclusion == "failure"
            and latest.error_class in ("infra", "retryable")
        )
        # Сбой ДОСТАВКИ сигнала (forward_error) -- не вердикт review: дедуп
        # review-fix его не запирает, повтор merger'а ограничен cap'ом
        # merge-failure ниже. Content/owner по-прежнему без повторов.
        delivery_retry = (
            retryable_failure and latest is not None and latest.forward_failed
        )
        review_fix_retry = delivery_retry
        # Review-fix ledger-гейт (reject-ветка): активный прогон на этом SHA
        # -- повторный dispatch review-fix не отправляется, train отложит
        # решение до завершения прогона (ledger-состояние читается
        # fail-closed: ошибка чтения = active).
        ledger = review_fix_ledger_state(gh_read, policy, head_sha)
        if ledger["active"]:
            log_retry_decision(
                channel_id=policy.channel_id,
                pr=policy.pr,
                head_sha=head_sha,
                stage=STAGE_META_REVIEW,
                attempt=len(prior),
                cap=0,
                retry_class="reject",
                action="stop",
            )
            return _skip(
                policy,
                review.reason + "; " + ledger["reason"],
                head_sha,
                stage=STAGE_META_REVIEW,
                attempt=len(prior),
                retry_class="reject",
            )
        if (reject_seen and not delivery_retry) or (
            prior and not retryable_failure
        ):
            log_retry_decision(
                channel_id=policy.channel_id,
                pr=policy.pr,
                head_sha=head_sha,
                stage=STAGE_META_REVIEW,
                attempt=len(prior),
                cap=0,
                retry_class="reject",
                action="stop",
            )
            return _skip(
                policy,
                review.reason
                + "; merger уже диспатчился на этот SHA -- review-fix "
                "не дублируется (повтор только на новом SHA)",
                head_sha,
                stage=STAGE_META_REVIEW,
                attempt=len(prior),
                retry_class="reject",
            )
        if latest is None:
            # Свободного merger-прогона на SHA ещё не было: один dispatch
            # для review-fix. Cap -- тот же merger-attempt cap, что и у
            # прочих стадий (0 = не диспатчить вовсе).
            cap = retry.max_merger_attempts
            if cap <= 0:
                log_retry_decision(
                    channel_id=policy.channel_id,
                    pr=policy.pr,
                    head_sha=head_sha,
                    stage=STAGE_META_REVIEW,
                    attempt=0,
                    cap=cap,
                    retry_class="reject",
                    action="stop",
                )
                return _skip(
                    policy,
                    review.reason
                    + f"; merger-attempt cap исчерпан (0/{cap})",
                    head_sha,
                    stage=STAGE_META_REVIEW,
                    attempt=0,
                    cap=cap,
                    retry_class="reject",
                )
            log_retry_decision(
                channel_id=policy.channel_id,
                pr=policy.pr,
                head_sha=head_sha,
                stage=STAGE_META_REVIEW,
                attempt=0,
                cap=cap,
                retry_class="reject",
                action="dispatch",
            )
            return Decision(
                channel_id=policy.channel_id,
                action="dispatch_merger",
                reason=(
                    review.reason
                    + "; dispatch merger'а для review-fix (merge reject'ом "
                    "запрещён, merger fail-closed)"
                ),
                repository=policy.repository,
                pr=policy.pr,
                head_sha=head_sha,
                dispatch_ref=dispatch_ref(policy),
                policy_ref=merger_policy_ref(policy),
                stage=STAGE_META_REVIEW,
                attempt=0,
                cap=cap,
                retry_class="reject",
                backoff=retry.backoff_for(1),
                review_fix=True,
            )
        # Прежний прогон упал retryable/infra: обычная retry-логика ниже
        # решит, положен ли ещё один dispatch в пределах cap'а. Reject уже
        # виденный merger'ом сюда не попадает (reject_seen выше).
    if review.kind == "pending":
        return _skip(policy, review.reason, head_sha)
    if review.kind in ("unavailable", "stale"):
        # Счёт -- по merger-попыткам (DispatchRecord), не по check run'ам:
        # один merger run делает внутренний повтор и оставляет 2 unavailable
        # check run'а, из-за чего прежний cap делал повтор недостижимым.
        stage = STAGE_META_REVIEW
        retry_class = review.kind
        attempt = history.attempts(
            channel_id=policy.channel_id,
            pr=policy.pr,
            head_sha=head_sha,
            stage=STAGE_META_REVIEW,
        )
        cap = retry.max_merger_attempts
        if attempt >= cap:
            log_retry_decision(
                channel_id=policy.channel_id,
                pr=policy.pr,
                head_sha=head_sha,
                stage=stage,
                attempt=attempt,
                cap=cap,
                retry_class=retry_class,
                action="stop",
            )
            return _skip(
                policy,
                review.reason
                + f"; merger-attempt cap исчерпан ({attempt}/{cap})",
                head_sha,
                stage=stage,
                attempt=attempt,
                cap=cap,
                retry_class=retry_class,
            )
        log_retry_decision(
            channel_id=policy.channel_id,
            pr=policy.pr,
            head_sha=head_sha,
            stage=stage,
            attempt=attempt,
            cap=cap,
            retry_class=retry_class,
            action="dispatch",
        )
        backoff = retry.backoff_for(attempt + 1)

    if protection_cache is None:
        protection_cache = {}
    producer = producer_state(
        gh_read,
        policy,
        head_sha,
        protection_cache=protection_cache,
        protection_gh=protection_gh,
        retry=retry,
    )
    if producer.kind in ("missing", "failure_retryable", "stale_pending"):
        # Producer-повтор разрешён только для [infra]/timeout/429, зависшего
        # pending по TTL и обычного missing -- и только в пределах cap'а.
        stage = STAGE_PRODUCER
        attempt = producer.attempts
        cap = retry.max_producer_attempts
        retry_class = producer.failure_class or producer.kind
        if attempt >= cap:
            # Бюджет попыток per exact head SHA исчерпан: НЕ терминальная
            # смерть. Канал откладывается (non-terminal skip): новые тики
            # пересмотрят его, новый head SHA получит свежий бюджет, а на
            # этом же head dispatch возобновится после cooldown-окна
            # (HARNESS_PRODUCER_ATTEMPTS_COOLDOWN_MINUTES). Анти-loop для
            # одного и того же head сохраняется: внутри окна dispatch'а нет.
            cooldown = retry.producer_attempts_cooldown_minutes
            log_retry_decision(
                channel_id=policy.channel_id,
                pr=policy.pr,
                head_sha=head_sha,
                stage=stage,
                attempt=attempt,
                cap=cap,
                retry_class=retry_class,
                action="stop",
            )
            return _skip(
                policy,
                f"producer: {producer.reason}; producer-attempt cap "
                f"исчерпан на этом head ({attempt}/{cap}) -- deferred "
                f"(non-terminal), повтор после cooldown {cooldown:g} мин "
                "или нового head SHA",
                head_sha,
                producer=producer,
                stage=stage,
                attempt=attempt,
                cap=cap,
                retry_class=retry_class,
                backoff=retry.backoff_for(attempt + 1),
            )
        log_retry_decision(
            channel_id=policy.channel_id,
            pr=policy.pr,
            head_sha=head_sha,
            stage=stage,
            attempt=attempt,
            cap=cap,
            retry_class=retry_class,
            action="dispatch",
        )
        return Decision(
            channel_id=policy.channel_id,
            action="dispatch_producer",
            reason=f"producer: {producer.reason}; merger в этом прогоне не диспатчится",
            repository=policy.repository,
            pr=policy.pr,
            head_sha=head_sha,
            dispatch_ref=(
                producer.spec.ref if producer.spec is not None else ""
            ),
            producer=producer,
            stage=stage,
            attempt=attempt,
            cap=cap,
            retry_class=retry_class,
            backoff=retry.backoff_for(attempt + 1),
        )
    if producer.kind in ("failure", "pending", "no_mapping", "unknown"):
        return _skip(policy, f"producer: {producer.reason}", head_sha, producer=producer)

    previous = history.for_sha(head_sha)
    # Active merger runs не привязываются к SHA из artifact'а (его ещё нет):
    # занятость lane канала проверяется в начале прогона и повторно
    # непосредственно перед каждым POST (LaneOccupancy).
    merged = [record for record in previous if record.merged]
    if merged:
        return _skip(
            policy,
            f"SHA уже смержен merger run {merged[0].run_id}",
            head_sha,
        )
    # Review-fix ledger-гейт (merge-путь): активный прогон на текущем head --
    # merge откладывается (не-терминальный skip, train повторит на следующем
    # тике). Иначе 26-минутный review-fix прогон умирает на пересборке/
    # смерженном PR (гонка 26.12). Fail-closed: ошибка чтения = active.
    ledger = review_fix_ledger_state(gh_read, policy, head_sha)
    if ledger["active"]:
        return _skip(policy, ledger["reason"], head_sha)
    retry_note = ""
    if previous:
        latest = max(previous, key=lambda record: record.run_id)
        if latest.conclusion == "failure":
            if review.kind in ("unavailable", "stale"):
                retry_note = (
                    f"; повтор после meta-review {review.kind} "
                    f"(merger attempt {attempt + 1}/{cap})"
                )
            elif (
                review.kind == "success"
                and latest.review_unavailable_run_id > 0
                and review.run_id
                > max(latest.review_run_id, latest.review_unavailable_run_id)
            ):
                # Recovery-proof: success появился ПОСЛЕ последнего review,
                # который видел упавший merger (тот падал из-за unavailable).
                # Это новый факт, а не повтор cached-состояния: ровно один
                # dispatch на каждый свежий success, reject сюда не попадает.
                retry_note = (
                    "; повтор после recovery-proof meta-review success "
                    f"(check id={review.run_id} новее review, который видел "
                    f"упавший merger)"
                )
            else:
                pre_attempts = history.attempts(
                    channel_id=policy.channel_id,
                    pr=policy.pr,
                    head_sha=head_sha,
                    stage=STAGE_PRE_REVIEW,
                )
                if (
                    not latest.meta_review_dispatched
                    and not latest.forward_failed
                    and pre_attempts <= retry.max_pre_review_retries
                ):
                    # Merger упал ДО dispatch'а meta-review (например blocked
                    # без producer-статуса). Train только что перепроверил все
                    # pre-review гейты, поэтому повтор допустим в пределах cap'а.
                    stage = STAGE_PRE_REVIEW
                    attempt = pre_attempts
                    cap = retry.max_pre_review_retries
                    retry_class = "pre_review"
                    backoff = retry.backoff_for(pre_attempts + 1)
                    retry_note = (
                        "; повтор после failure до meta-review "
                        f"(run {latest.run_id}, attempt {pre_attempts}/{cap})"
                    )
                    log_retry_decision(
                        channel_id=policy.channel_id,
                        pr=policy.pr,
                        head_sha=head_sha,
                        stage=stage,
                        attempt=attempt,
                        cap=cap,
                        retry_class=retry_class,
                        action="retry",
                    )
                elif latest.error_class in ("infra", "retryable"):
                    merge_attempts = history.attempts(
                        channel_id=policy.channel_id,
                        pr=policy.pr,
                        head_sha=head_sha,
                        stage=STAGE_MERGE_FAILURE,
                    )
                    if merge_attempts <= retry.max_merge_failure_retries:
                        stage = STAGE_MERGE_FAILURE
                        attempt = merge_attempts
                        cap = retry.max_merge_failure_retries
                        retry_class = latest.error_class
                        backoff = retry.backoff_for(merge_attempts + 1)
                        retry_note = (
                            "; повтор после merge failure "
                            f"error_class={latest.error_class} "
                            f"(attempt {merge_attempts}/{cap})"
                        )
                        log_retry_decision(
                            channel_id=policy.channel_id,
                            pr=policy.pr,
                            head_sha=head_sha,
                            stage=stage,
                            attempt=attempt,
                            cap=cap,
                            retry_class=retry_class,
                            action="retry",
                        )
                    else:
                        log_retry_decision(
                            channel_id=policy.channel_id,
                            pr=policy.pr,
                            head_sha=head_sha,
                            stage=STAGE_MERGE_FAILURE,
                            attempt=merge_attempts,
                            cap=retry.max_merge_failure_retries,
                            retry_class=latest.error_class,
                            action="stop",
                        )
                        return _skip(
                            policy,
                            f"предыдущий dispatch (run {latest.run_id}) на этот "
                            f"SHA завершился failure ({latest.error_class}); "
                            "cap merge-failure повторов исчерпан",
                            head_sha,
                            stage=STAGE_MERGE_FAILURE,
                            attempt=merge_attempts,
                            cap=retry.max_merge_failure_retries,
                            retry_class=latest.error_class,
                        )
                elif latest.error_class:
                    # owner/content -- сигнал владельцу/ревью-фиксу, 0 повторов.
                    log_retry_decision(
                        channel_id=policy.channel_id,
                        pr=policy.pr,
                        head_sha=head_sha,
                        stage="merge_failure_" + latest.error_class,
                        attempt=1,
                        cap=0,
                        retry_class=latest.error_class,
                        action="stop",
                    )
                    return _skip(
                        policy,
                        f"предыдущий dispatch (run {latest.run_id}) на этот SHA "
                        f"завершился failure error_class={latest.error_class}; "
                        "нужен owner/review-fix, повторов нет",
                        head_sha,
                        retry_class=latest.error_class,
                    )
                else:
                    log_retry_decision(
                        channel_id=policy.channel_id,
                        pr=policy.pr,
                        head_sha=head_sha,
                        stage="post_review",
                        attempt=1,
                        cap=0,
                        retry_class="failure",
                        action="stop",
                    )
                    return _skip(
                        policy,
                        f"предыдущий dispatch (run {latest.run_id}) на этот SHA "
                        "завершился failure; без нового SHA не повторяем",
                        head_sha,
                    )

    reason = "готов: PR open/non-draft, refs/SHA exact, files=allowed_paths, native success"
    reason += retry_note
    return Decision(
        channel_id=policy.channel_id,
        action="dispatch_merger",
        reason=reason,
        repository=policy.repository,
        pr=policy.pr,
        head_sha=head_sha,
        dispatch_ref=dispatch_ref(policy),
        policy_ref=merger_policy_ref(policy),
        producer=producer,
        stage=stage,
        attempt=attempt,
        cap=cap,
        retry_class=retry_class,
        backoff=backoff,
        review_fix=review_fix_retry,
    )


# ---------------------------------------------------------------- snap priority
def snap_kill_switch(env: Mapping[str, str] | None = None) -> bool:
    """HARNESS_SNAP_DECISIONS=0 выключает Snap-слой (контракт snap_priority)."""
    source = os.environ if env is None else env
    return str(source.get(snap_priority.KILL_SWITCH_ENV, "")).strip() == "0"


def snap_state(
    policy: mdm.ChannelPolicy, *, lane_remaining: int
) -> dict[str, Any]:
    """Policy-метаданные канала для Snap: без SHA/title/body/токенов.

    ``files`` -- декларированная policy-зона канала (allowed_paths), а не
    список файлов PR: Snap видит policy, а не содержимое ветки.
    """
    return {
        "channel_id": policy.channel_id,
        "repository": policy.repository,
        "pr": policy.pr,
        "base_ref": policy.base_ref,
        "head_ref": policy.head_ref,
        "issue": policy.issue,
        "lane_remaining": lane_remaining,
        "files": list(policy.allowed_paths) if policy.allowed_paths else [],
    }


def snap_prioritize(
    ready: list[Decision],
    channels: Mapping[str, mdm.ChannelPolicy],
    lane_capacity: Mapping[str, int],
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[list[Decision], dict[str, Any]]:
    """Переставить готовые решения Snap'ом; вернуть ``(порядок, audit)``.

    Snap -- только decision-слой ПОРЯДКА: результат обязан быть перестановкой
    кандидатов, ничего не добавляется и не теряется. Жёсткие гейты
    (dispatch_limit, lane_capacity, дедуп PR/head) применяются после, к его
    порядку, поэтому Snap не может выдать больше dispatch'ей, чем разрешено.

    Недоступность клиента, исключение, мусорный ответ или kill-switch
    ``HARNESS_SNAP_DECISIONS=0`` возвращают прежний детерминированный порядок
    (channel_id). Audit не содержит секретов: только id каналов и E-оценки.
    """
    ids = [decision.channel_id for decision in ready]
    audit: dict[str, Any] = {
        "used": False,
        "reason": "",
        "order": list(ids),
        "expected": {},
    }
    if not ids:
        audit["reason"] = "нет готовых кандидатов"
        return ready, audit
    if snap_kill_switch(env):
        audit["reason"] = f"kill-switch {snap_priority.KILL_SWITCH_ENV}=0"
        return ready, audit
    if len(ids) < snap_priority.MIN_SNAP_CANDIDATES:
        audit["reason"] = (
            "кандидатов меньше "
            f"{snap_priority.MIN_SNAP_CANDIDATES} -- Snap не спрашивается"
        )
        return ready, audit
    state = {
        decision.channel_id: snap_state(
            channels[decision.channel_id],
            lane_remaining=lane_capacity.get(decision.repository.casefold(), 0),
        )
        for decision in ready
    }
    expected: dict[str, float] = {}
    try:
        order = snap_priority.rank_ready(state, ids, expected_out=expected)
    except Exception as exc:  # noqa: BLE001 -- Snap не имеет права ронять train
        audit["reason"] = (
            f"Snap недоступен ({type(exc).__name__}: {str(exc)[:200]}) -- "
            "оставлен детерминированный порядок"
        )
        return ready, audit
    audit["expected"] = {
        channel_id: expected[channel_id] for channel_id in sorted(expected)
    }
    if order is None:
        audit["reason"] = (
            "Snap недоступен или ответ не прошёл пороги -- "
            "оставлен детерминированный порядок"
        )
        return ready, audit
    if len(set(order)) != len(ids) or sorted(order) != sorted(ids):
        audit["reason"] = (
            "Snap вернул не перестановку кандидатов -- "
            "оставлен детерминированный порядок"
        )
        return ready, audit
    by_id = {decision.channel_id: decision for decision in ready}
    audit["used"] = True
    audit["reason"] = "Snap переставил порядок готовых каналов"
    audit["order"] = list(order)
    return [by_id[channel_id] for channel_id in order], audit


def _pick_best_for_pr(
    candidates: list[Decision],
    channels: Mapping[str, mdm.ChannelPolicy],
    gh_read: Any,
) -> tuple[Decision | None, str | None]:
    """Один кандидат на dispatch для (полоса, PR) или отказ с причиной.

    При единственном канале -- он же. При нескольких каналах одного PR
    выбирается тот, чей ``allowed_paths`` совпадает с актуальным списком
    файлов PR (Files API, уже читаемый train'ом для проверки путей). Если
    подходящих каналов больше одного или ни одного -- fail-closed: ``None``
    + причина skip'а. Канал без ``allowed_paths`` (не ограничен по путям) не
    претендует на совпадение, но при полном отсутствии подходящих деградирует
    к первому по порядку (прежнее поведение).
    """
    if len(candidates) == 1:
        return candidates[0], None
    pr = str(candidates[0].pr)
    policy = channels[candidates[0].channel_id]
    try:
        pr_payload = mdm.get_pr(gh_read, policy)
        entries = mdm.get_pr_files(gh_read, policy, pr_payload)
        actual = {str(entry.get("filename") or "") for entry in entries}
    except (mdm.ManualDevMergeError, GitHubError):
        actual = None
    matching = [
        decision
        for decision in candidates
        if channels[decision.channel_id].allowed_paths is not None
        and actual is not None
        and set(channels[decision.channel_id].allowed_paths) == actual
    ]
    if len(matching) == 1:
        return matching[0], None
    if len(matching) > 1:
        ids = ", ".join(decision.channel_id for decision in candidates)
        return None, f"duplicate channels for PR {pr}: {ids}"
    unrestricted = [
        decision
        for decision in candidates
        if channels[decision.channel_id].allowed_paths is None
    ]
    if unrestricted:
        return unrestricted[0], None
    if actual is not None:
        return (
            None,
            f"no channel's allowed_paths matches the diff of PR #{pr}",
        )
    return None, f"could not read PR #{pr} files to check paths"


# --------------------------------------------------------------- auto channels
# T133(2) владельца: «каналы и проверки должны происходить сами, без ручных
# сборок A».  Здесь train только ОБНАРУЖИВАЕТ merge-ready PR без канала и
# кладёт готовый policy-драфт (YAML + guard + PR-описание) в plan artifact:
# train остаётся read-only by design (GET'ы + dispatch POST'ы).  Применяет
# драфт отдельный workflow ``auto-channel.yml`` через ``scripts/auto_channel.py``
# (channel_gen add/self, offline strict gate, ветка/PR).
#
# Флаг -- декларативная ёмкость (repository variable HARNESS_AUTO_CHANNELS):
# отсутствие/мусор = прежнее поведение off, никаких хардкодов.
AUTO_CHANNELS_ENV = "HARNESS_AUTO_CHANNELS"
AUTO_CHANNELS_TRUE = frozenset({"1", "true", "yes", "on"})
AUTO_CHANNEL_MARKER = "[auto-channel]"
# Сколько meta-review можно запустить за один цикл train'а для PR без
# канала (review отсутствует на exact SHA): все review-потоки всё равно
# сериализуются lease'ами ревьюера, а без лимита один цикл высыпал бы
# десятки dispatch'ей в занятые потоки (capacity exhausted).
AUTO_REVIEW_DISPATCH_LIMIT = 6


def auto_channels_flag(env: Mapping[str, str] | None = None) -> tuple[bool, str]:
    """(включено?, причина) для ``HARNESS_AUTO_CHANNELS``; default off.

    Включает только явное ``1/true/yes/on``.  Отсутствие/пусто -- тихий off
    (прежнее поведение); мусор -- off + warning в stderr, чтобы ошибка
    конфигурации была видна в логе, а не тихо меняла поведение.
    """
    source = os.environ if env is None else env
    raw = str(source.get(AUTO_CHANNELS_ENV) or "").strip()
    if not raw:
        return False, f"{AUTO_CHANNELS_ENV} не задан -- авто-каналы выключены"
    if raw.lower() in AUTO_CHANNELS_TRUE:
        return True, f"{AUTO_CHANNELS_ENV}={raw}"
    print(
        f"merge_train: WARNING {AUTO_CHANNELS_ENV}={raw!r} некорректен "
        "(нужно 1/true/yes/on) -- авто-каналы выключены",
        file=sys.stderr,
    )
    return False, f"{AUTO_CHANNELS_ENV}={raw!r} некорректен -- авто-каналы выключены"


@dataclass(frozen=True)
class AutoChannelProposal:
    """Готовый policy-драфт для PR без канала (read-only, ничего не мутирует).

    ``manifest_text``/``guard_text`` -- результат ``channel_gen add`` поверх
    текущего main-checkout'а; ``pr_title``/``pr_body`` -- описание policy-PR.
    Секретов здесь нет и быть не может: только public-метаданные PR и policy.
    """

    channel_id: str
    repository: str
    pr: int
    head_ref: str
    head_sha: str
    native_checks: tuple[str, ...]
    allowed_paths: tuple[str, ...]
    review_run_id: int
    manifest_text: str
    guard_text: str
    pr_title: str
    pr_body: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "channel_id": self.channel_id,
            "repository": self.repository,
            "pr": self.pr,
            "head_ref": self.head_ref,
            "head_sha": self.head_sha,
            "native_checks": list(self.native_checks),
            "allowed_paths": list(self.allowed_paths),
            "review_run_id": self.review_run_id,
            "manifest_text": self.manifest_text,
            "guard_text": self.guard_text,
            "pr_title": self.pr_title,
            "pr_body": self.pr_body,
        }


def _policy_path_set(raw: Mapping[str, Any]) -> frozenset[str] | None:
    """Валидный непустой allowed_paths записи policy (иначе None)."""
    paths = raw.get("allowed_paths")
    if isinstance(paths, list) and paths and all(isinstance(p, str) for p in paths):
        return frozenset(paths)
    return None


def _policy_coverage(
    channels: Mapping[str, Any],
    *,
    repository: str,
    pr: int,
    head_ref: str,
    channel_id: str,
    where: str,
    allowed_paths: Sequence[str] | None = None,
) -> str:
    """Причина, почему запись для PR уже существует (или "").

    ``allowed_paths`` (live file-set кандидата) включает семантику
    superseded-каналов (``_duplicate_finding``/W-DUP): запись того же PR с
    ДРУГИМ валидным набором путей не блокирует новый канал с суффиксом id
    (merger сравнивает file-set точно, сматчится максимум одна запись).
    Запись с тем же набором, null/битым allowed_paths или чужой head_ref
    по-прежнему блокирует (иначе E-DUP-PR/HEAD или дубль dispatch'а).
    """
    if channel_id in channels:
        return f"канал {channel_id} уже есть в {where}"
    live = frozenset(allowed_paths) if allowed_paths is not None else None
    for other, raw in sorted(channels.items()):
        if not isinstance(raw, dict):
            continue
        same_pr = raw.get("repository") == repository and raw.get("pr") == pr
        same_head = (
            raw.get("repository") == repository and raw.get("head_ref") == head_ref
        )
        if not (same_pr or same_head):
            continue
        if live is not None and same_pr:
            recorded = _policy_path_set(raw)
            if recorded is not None and recorded != live:
                # drifted-запись того же PR: новый канал с live-набором и
                # отличным id допустим (W-DUP), старую не переписываем.
                continue
        if same_pr:
            return f"канал {other} уже покрывает {repository}#{pr} в {where}"
        return f"head_ref {head_ref!r} уже занят каналом {other} в {where}"
    return ""


class PolicyDraftIndex:
    """Live-проверка «канала ещё нет»: main + открытые policy-PR.

    Локальный checkout может отставать от main, а открытая policy-ветка уже
    содержит черновик записи -- повторный proposal создал бы дубль.  Policy
    читается по ref через contents API (только GET); ошибка чтения -- отказ от
    proposal (fail-closed), а не догадка.
    """

    def __init__(self, gh_read: Any) -> None:
        self._gh = gh_read
        self._main: dict[str, dict[str, Any]] | None = None
        self._open_docs: dict[int, dict[str, dict[str, Any]]] | None = None

    @staticmethod
    def _parse_contents(data: Any, ref: str) -> dict[str, dict[str, Any]]:
        if not isinstance(data, dict):
            raise MergeTrainError(
                f"policy {ref}: GitHub вернул неожиданный payload contents"
            )
        if str(data.get("encoding") or "") != "base64" or not data.get("content"):
            raise MergeTrainError(f"policy {ref}: contents API без base64 content")
        try:
            compact = "".join(str(data.get("content") or "").split())
            raw = base64.b64decode(compact, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise MergeTrainError(f"policy {ref}: невалидный base64: {exc}") from exc
        if len(raw) > mdm.MAX_POLICY_FILE_BYTES:
            raise MergeTrainError(
                f"policy {ref}: blob too large ({len(raw)} > "
                f"{mdm.MAX_POLICY_FILE_BYTES} bytes; fail-closed)"
            )
        try:
            doc = yaml.safe_load(raw)
        except (yaml.YAMLError, RecursionError) as exc:
            raise MergeTrainError(f"policy {ref}: не YAML: {exc}") from exc
        entries = doc.get("channels") if isinstance(doc, dict) else None
        if not isinstance(entries, dict):
            raise MergeTrainError(f"policy {ref}: нет channels mapping")
        return {
            str(channel_id): entry
            for channel_id, entry in entries.items()
            if isinstance(entry, dict)
        }

    def _channels_at(self, ref: str) -> dict[str, dict[str, Any]]:
        quoted = urllib.parse.quote(ref, safe="")
        data = self._gh.get(
            f"/repos/{MANAGE_REPO}/contents/{POLICY_FILE}?ref={quoted}"
        )
        return self._parse_contents(data, ref)

    def main_channels(self) -> dict[str, dict[str, Any]]:
        if self._main is None:
            self._main = self._channels_at(DEFAULT_BRANCH)
        return self._main

    def open_policy_channels(self) -> dict[int, dict[str, dict[str, Any]]]:
        if self._open_docs is not None:
            return self._open_docs
        docs: dict[int, dict[str, dict[str, Any]]] = {}
        for pull in cg.list_open_pulls(cg.ApiCache(self._gh), MANAGE_REPO):
            number = pull.get("number")
            head = pull.get("head") if isinstance(pull.get("head"), dict) else {}
            sha = str(head.get("sha") or "")
            if not sha or not isinstance(number, int) or isinstance(number, bool):
                continue
            try:
                docs[number] = self._channels_at(sha)
            except GitHubError as exc:
                if exc.status != 404:
                    raise
                docs[number] = {}
        self._open_docs = docs
        return docs

    def blocking_reason(
        self,
        *,
        repository: str,
        pr: int,
        head_ref: str,
        channel_id: str,
        allowed_paths: Sequence[str] | None = None,
    ) -> str:
        reason = _policy_coverage(
            self.main_channels(),
            repository=repository,
            pr=pr,
            head_ref=head_ref,
            channel_id=channel_id,
            where=f"policy {DEFAULT_BRANCH}",
            allowed_paths=allowed_paths,
        )
        if reason:
            return reason
        for number, doc in sorted(self.open_policy_channels().items()):
            reason = _policy_coverage(
                doc,
                repository=repository,
                pr=pr,
                head_ref=head_ref,
                channel_id=channel_id,
                where=f"открытой policy-PR #{number}",
                allowed_paths=allowed_paths,
            )
            if reason:
                return reason
        return ""

    def taken_channel_ids(self) -> set[str]:
        """Все занятые channel_id: live main + открытые policy-PR."""
        ids = set(self.main_channels())
        for doc in self.open_policy_channels().values():
            ids.update(doc)
        return ids


def offline_channel_gate(manifest_text: str, guard_text: str) -> list[str]:
    """``channel_gen check --offline --strict`` по сгенерированному драфту.

    Драфт пишется во временные файлы и проверяется теми же правилами, что CI
    policy-PR (схема, дубли, guard-множества), без единого API-вызова.  Пустой
    список = чисто; иначе -- ERROR-причины, по которым proposal не выдаётся.
    """
    with tempfile.TemporaryDirectory(prefix="auto-channel-") as tmp:
        manifest_path = Path(tmp) / POLICY_FILE
        guard_path = Path(tmp) / "test_manual_dev_merge.py"
        manifest_path.write_text(manifest_text, encoding="utf-8")
        guard_path.write_text(guard_text, encoding="utf-8")
        generator = cg.ChannelGen(
            None, cg.PolicyManifest(manifest_path), cg.GuardTest(guard_path)
        )
        result = generator.check(offline=True, strict=True, require_guard=True)
        return [
            f"{finding.code} {finding.channel}: {finding.detail}"
            for finding in result.findings
            if finding.effective_severity(True) == "error"
        ]


def _proposal_body(
    candidate: cg.Candidate,
    review: ReviewState,
    *,
    superseded_of: str = "",
) -> str:
    native = ", ".join(
        f"{name}={candidate.native.get(name, 'missing')}"
        for name in candidate.native_checks
    )
    lines = [
        f"Авто-канал (T133(2)): policy-запись для {candidate.repo}#{candidate.pr}.",
        "",
        f"- канал: `{candidate.channel_id}`",
        f"- exact head: `{candidate.head_sha}`",
        f"- native checks: {native}",
        f"- независимый meta-review: `approve` на exact head (check id={review.run_id})",
        f"- allowed_paths: {len(candidate.allowed_paths)} файл(ов) из Files API",
    ]
    if superseded_of:
        lines.extend(
            [
                "",
                f"Superseded-канал: у {candidate.repo}#{candidate.pr} уже есть "
                f"enabled-канал `{superseded_of}` с другим `allowed_paths` "
                "(дрейф file-set PR). Старая запись остаётся как audit (I6), "
                "merger сравнивает file-set точно (`check_path_policy`), "
                f"поэтому новый канал `{candidate.channel_id}` получает "
                "суффикс-id и точные live-пути. Дубликат repo+PR/head_ref с "
                "разными наборами путей -- advisory W-DUP "
                "(`channel_gen._duplicate_finding`), не E-DUP.",
            ]
        )
    lines.extend(
        [
            "",
            "Запись и guard-множества сгенерированы `channel_gen add`; self-канал "
            "этого policy-PR добавляется `channel_gen self` после создания PR.",
            "",
            "Почему PR открывает отдельный workflow, а не merge-train: train "
            "read-only by design (GET + dispatch POST); открытие PR требует "
            "contents/pull-requests write, поэтому train только предлагает "
            "драфт в plan artifact, а применяет его "
            "`.github/workflows/auto-channel.yml`.",
        ]
    )
    return "\n".join(lines)


def plan_auto_channels(
    gh_read: Any,
    channels: Mapping[str, mdm.ChannelPolicy],
    *,
    manifest_path: Path,
    guard_path: Path,
    reviewer_app_id: int,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Read-only discovery: готовые PR без канала -> policy-драфты.

    Сканируются только repository, которые уже присутствуют в enabled
    policy (никакого нового списка репо и хардкодов).  PR считается готовым
    ровно при: open/non-draft/base main/mergeable/native success на exact
    head (вердикт ``candidate`` channel_gen'а), независимом meta-review
    ``approve`` на exact head, отсутствии записи (id/repo+PR/head_ref) в live
    main и открытых policy-PR, успешном ``channel_gen add`` и чистом offline
    strict gate.  Любое сомнение -- skip с причиной, а не proposal.
    """
    enabled, flag_reason = auto_channels_flag(env)
    plan: dict[str, Any] = {
        "enabled": enabled,
        "reason": flag_reason,
        "repositories": [],
        "proposed": [],
        "skipped": [],
        "meta_review_dispatches": [],
    }
    if not enabled:
        return plan
    try:
        manifest = cg.PolicyManifest(manifest_path)
        guard = cg.GuardTest(guard_path)
        if not guard.exists:
            raise cg.ChannelGenError(f"guard-тест не найден: {guard_path}")
    except cg.ChannelGenError as exc:
        plan["reason"] = f"channel_gen: {exc}"
        return plan
    repositories = sorted({policy.repository for policy in channels.values()})
    plan["repositories"] = repositories
    if not repositories:
        plan["reason"] = "нет enabled каналов -- нечего сканировать"
        return plan
    generator = cg.ChannelGen(cg.ApiCache(gh_read), manifest, guard)
    drafts = PolicyDraftIndex(gh_read)

    def skip(repository: str, pr: int, channel_id: str, reason: str) -> None:
        plan["skipped"].append(
            {
                "repository": repository,
                "pr": pr,
                "channel_id": channel_id,
                "reason": reason,
            }
        )

    for repository in repositories:
        try:
            candidates = generator.scan([repository])
        except (GitHubError, cg.ChannelGenError) as exc:
            # GITHUB_TOKEN привязан к repository job'а: чужой repo может
            # ответить 403/404. Это не повод валить train -- пропускаем.
            skip(repository, 0, "", f"scan: {exc}")
            continue
        lenient_now = generator.manifest.lenient_channels()
        for candidate in candidates:
            superseded_of = ""
            if candidate.verdict == "existing":
                # Superseded-путь: enabled-канал того же PR дрейфовал по
                # allowed_paths (live file-set изменился с момента записи).
                # Merger сравнивает file-set точно (check_path_policy:
                # actual != expected -> отказ), поэтому старый канал не
                # сматчится никогда.  Политика допускает второй канал того
                # же PR с другим набором путей (W-DUP, _duplicate_finding);
                # его id -- суффикс (<slug>-<pr>b, прецедент fah-core-366b).
                # Остальные гейты -- те же, что у обычного кандидата:
                # open/non-draft/base main/mergeable/native success.
                superseded_of = cg.superseded_drift_existing(
                    candidate, lenient_now
                )
                if not superseded_of:
                    continue
                if candidate.gate_verdict != "candidate":
                    skip(
                        candidate.repo,
                        candidate.pr,
                        candidate.channel_id,
                        f"existing channel {superseded_of} drifted, but PR not "
                        f"merge-ready: gate_verdict={candidate.gate_verdict}",
                    )
                    continue
            elif candidate.verdict != "candidate":
                # duplicate-head/stacked/draft/missing-native/
                # not-mergeable/missing-context -- не готов к каналу.
                continue
            auto_label = mdm.pr_unconfirmed_label(prefix="merge_train")
            auto_names = tuple(getattr(candidate, "labels", ()) or ())
            if any(
                str(name).strip().casefold() == auto_label.casefold()
                for name in auto_names
            ):
                skip(
                    candidate.repo,
                    candidate.pr,
                    candidate.channel_id,
                    f"PR помечен {auto_label}: канал не создаётся до снятия "
                    "(unconfirmed issue)",
                )
                continue
            if same_repo(candidate.repo, MANAGE_REPO) and tuple(
                candidate.allowed_paths
            ) == tuple(sorted(cg.POLICY_PR_PATHS)):
                # Policy-PR получает self-канал через ``channel_gen self``
                # (после создания PR), а не обычную add-запись: id совпал бы с
                # self-каналом и сломал бы E-DUP-PR.  Точное равенство, как в
                # channel_gen self_channel: PR, лишь затрагивающий один из
                # policy-файлов (merger-code PR), — обычный кандидат add.
                skip(
                    candidate.repo,
                    candidate.pr,
                    candidate.channel_id,
                    "policy-PR: канал добавляется channel_gen self, не auto add",
                )
                continue
            proposed_id = candidate.channel_id
            if superseded_of:
                try:
                    proposed_id = cg.next_superseded_channel_id(
                        candidate.repo,
                        candidate.pr,
                        set(lenient_now) | drafts.taken_channel_ids(),
                    )
                except (GitHubError, MergeTrainError, cg.ChannelGenError) as exc:
                    skip(
                        candidate.repo,
                        candidate.pr,
                        candidate.channel_id,
                        f"superseded channel id: {exc}",
                    )
                    continue
            probe = mdm.ChannelPolicy(
                channel_id=proposed_id,
                enabled=False,
                repository=candidate.repo,
                base_ref=candidate.base_ref or DEFAULT_BRANCH,
                head_ref=candidate.head_ref,
                pr=candidate.pr,
                native_checks=candidate.native_checks,
                issue=None,
                issue_repo=None,
                allowed_paths=None,
            )
            try:
                review = classify_meta_review(
                    gh_read, probe, candidate.head_sha, reviewer_app_id
                )
            except GitHubError as exc:
                # Discovery -- вспомогательный шаг: сбой чтения (403/404/5xx)
                # одного PR не валит весь train, а честно скипает кандидата.
                skip(
                    candidate.repo,
                    candidate.pr,
                    proposed_id,
                    f"meta-review недоступен: HTTP {exc.status}",
                )
                continue
            # kind=unavailable в пределах cap'а повторов тоже передиспатчится:
            # без этого auto-кандидат на SHA с cached unavailable (напр. бурст
            # 429 в момент первого ревью) зависал навсегда -- никто не запускал
            # повторное ревью (live-кейс 31.12: четыре PR, availability
            # восстановилась, а auto-путь их больше не трогал).
            # unavailable_count -- подряд после последнего success на SHA;
            # cap -- тот же max_merger_attempts, что и у канального пути.
            _unavailable_retryable = (
                review.kind == "unavailable"
                and review.unavailable_count
                < retry_policy(env).max_merger_attempts
            )
            if review.kind == "none" or _unavailable_retryable:
                # Чека на exact SHA ещё нет (или он unavailable в пределах
                # cap'а): харнес запускает review сам (оператор больше не
                # нужен для каждого PR). В apply-фазе main dispatch'ит
                # meta-review с proposed channel_id; approve придёт следующим
                # циклом -> proposal канала. Cached reject сюда не попадает
                # (kind=reject -> skip ниже).
                if len(plan["meta_review_dispatches"]) < AUTO_REVIEW_DISPATCH_LIMIT:
                    plan["meta_review_dispatches"].append(
                        {
                            "repository": candidate.repo,
                            "pr": candidate.pr,
                            "channel_id": proposed_id,
                            "head_sha": candidate.head_sha,
                            "head_ref": candidate.head_ref,
                        }
                    )
                else:
                    skip(
                        candidate.repo,
                        candidate.pr,
                        proposed_id,
                        "meta-review: none (лимит review-dispatch'ей за цикл)",
                    )
                continue
            if review.kind != "success":
                skip(
                    candidate.repo,
                    candidate.pr,
                    proposed_id,
                    f"meta-review: {review.kind} ({review.reason})",
                )
                continue
            try:
                blocked = drafts.blocking_reason(
                    repository=candidate.repo,
                    pr=candidate.pr,
                    head_ref=candidate.head_ref,
                    channel_id=proposed_id,
                    allowed_paths=candidate.allowed_paths,
                )
            except (GitHubError, MergeTrainError, cg.ChannelGenError) as exc:
                blocked = f"policy draft index: {exc} -- proposal отменён (fail-closed)"
            if blocked:
                skip(candidate.repo, candidate.pr, proposed_id, blocked)
                continue
            try:
                outcome = generator.add(
                    repository,
                    [candidate.pr],
                    write=False,
                    superseded_id=proposed_id if superseded_of else None,
                )
            except GitHubError as exc:
                if exc.status not in (403, 404):
                    raise
                skip(
                    candidate.repo,
                    candidate.pr,
                    proposed_id,
                    f"channel_gen add: GitHub HTTP {exc.status}",
                )
                continue
            except cg.ChannelGenError as exc:
                skip(candidate.repo, candidate.pr, proposed_id, f"channel_gen add: {exc}")
                continue
            if outcome.refused:
                detail = next(
                    (
                        action.detail
                        for action in outcome.actions
                        if action.action == "refused"
                    ),
                    "",
                )
                skip(
                    candidate.repo,
                    candidate.pr,
                    proposed_id,
                    f"channel_gen add refused: {detail}",
                )
                continue
            if not outcome.changed:
                skip(
                    candidate.repo,
                    candidate.pr,
                    proposed_id,
                    "channel_gen add: no changes (канал уже есть)",
                )
                continue
            gate_errors = offline_channel_gate(
                outcome.manifest_text, outcome.guard_text
            )
            if gate_errors:
                skip(
                    candidate.repo,
                    candidate.pr,
                    proposed_id,
                    "offline gate: " + "; ".join(gate_errors[:5]),
                )
                continue
            proposed_candidate = (
                replace(candidate, channel_id=proposed_id)
                if proposed_id != candidate.channel_id
                else candidate
            )
            plan["proposed"].append(
                AutoChannelProposal(
                    channel_id=proposed_id,
                    repository=candidate.repo,
                    pr=candidate.pr,
                    head_ref=candidate.head_ref,
                    head_sha=candidate.head_sha,
                    native_checks=candidate.native_checks,
                    allowed_paths=candidate.allowed_paths,
                    review_run_id=review.run_id,
                    manifest_text=outcome.manifest_text,
                    guard_text=outcome.guard_text,
                    pr_title=(
                        f"{AUTO_CHANNEL_MARKER} {proposed_id}: "
                        f"policy для {candidate.repo}#{candidate.pr}"
                    ),
                    pr_body=_proposal_body(
                        proposed_candidate,
                        review,
                        superseded_of=superseded_of,
                    ),
                ).as_dict()
            )
    plan["reason"] = (
        f"предложено {len(plan['proposed'])} канал(ов)"
        if plan["proposed"]
        else "нет готовых PR без канала"
    )
    return plan


# ------------------------------------------------------- policy-PR bootstrap
# Корень второго порядка: новый PR не имеет канала в main, значит train не
# строит для него Decision, meta-review не диспатчится, merger не
# диспатчится. auto-channel открывает policy-PR, но его self-канал
# существует только в ветке, а у auto-channel App-токена нет actions: write.
# Train -- единственный компонент, который и видит открытые policy-PR, и
# имеет APP_TOKEN с actions: write. Поэтому он доставляет ОДИН
# merger-dispatch на (policy-PR, exact head) через уже существующий trusted
# путь policy_ref: merger сам валидирует branch-запись, native checks,
# meta-review и exact SHA. Train ничего не мержит и не создаёт статусов.
#
# Флаг -- декларативная ёмкость (repository variable), default off: как и
# авто-каналы, это новая мутирующая возможность, которую включает владелец.
POLICY_PR_BOOTSTRAP_ENV = "HARNESS_POLICY_PR_BOOTSTRAP"
POLICY_PR_BOOTSTRAP_TRUE = frozenset({"1", "true", "yes", "on"})
POLICY_PR_BRANCH_PREFIX = "auto/channel/"
# Автор policy-PR -- App ``free-autonomy-harness-settings`` (тот же bot,
# которым train диспатчит merger). Чужой автор -- не наш PR.
POLICY_PR_AUTHOR = MERGER_BOT_ACTOR
# Точный title, который генерирует auto-channel proposal:
# ``[auto-channel] <channel_id>: policy для <owner/repo>#<pr>``.
POLICY_PR_TITLE_RE = re.compile(
    re.escape(AUTO_CHANNEL_MARKER)
    + r" (?P<channel_id>[A-Za-z0-9._-]+): policy для "
    r"(?P<repository>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(?P<pr>[0-9]+)$"
)


def policy_pr_bootstrap_flag(
    env: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """(включено?, причина) для ``HARNESS_POLICY_PR_BOOTSTRAP``; default off.

    Только явное ``1/true/yes/on`` включает; пусто -- тихий off (прежнее
    поведение), мусор -- off + warning, чтобы ошибка конфигурации была видна.
    """
    source = os.environ if env is None else env
    raw = str(source.get(POLICY_PR_BOOTSTRAP_ENV) or "").strip()
    if not raw:
        return (
            False,
            f"{POLICY_PR_BOOTSTRAP_ENV} не задан -- policy-PR bootstrap выключен",
        )
    if raw.lower() in POLICY_PR_BOOTSTRAP_TRUE:
        return True, f"{POLICY_PR_BOOTSTRAP_ENV}={raw}"
    print(
        f"merge_train: WARNING {POLICY_PR_BOOTSTRAP_ENV}={raw!r} некорректен "
        "(нужно 1/true/yes/on) -- policy-PR bootstrap выключен",
        file=sys.stderr,
    )
    return (
        False,
        f"{POLICY_PR_BOOTSTRAP_ENV}={raw!r} некорректен -- выключен",
    )


@dataclass(frozen=True)
class PolicyPrCandidate:
    """auto-channel policy-PR с валидным self-каналом в ветке (данные)."""

    pr: int
    head_ref: str
    head_sha: str
    channel_id: str
    policy: mdm.ChannelPolicy

    def as_dict(self) -> dict[str, Any]:
        return {
            "pr": self.pr,
            "head_ref": self.head_ref,
            "head_sha": self.head_sha,
            "channel_id": self.channel_id,
        }


def policy_pr_shape_problem(pull: Mapping[str, Any]) -> str:
    """Почему открытый pull -- НЕ auto-channel policy-PR ("" = это он)."""
    number = pull.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        return "номер PR некорректен"
    head = pull.get("head") if isinstance(pull.get("head"), dict) else {}
    head_repo = head.get("repo") if isinstance(head.get("repo"), dict) else {}
    full_name = str((head_repo or {}).get("full_name") or "")
    if not same_repo(full_name, MANAGE_REPO):
        return f"head repo {full_name or 'missing'!r} != {MANAGE_REPO}"
    branch = str(head.get("ref") or "")
    if not branch.startswith(POLICY_PR_BRANCH_PREFIX):
        return f"ветка {branch!r} не {POLICY_PR_BRANCH_PREFIX}*"
    user = pull.get("user") if isinstance(pull.get("user"), dict) else {}
    author = str((user or {}).get("login") or "")
    if author != POLICY_PR_AUTHOR:
        return f"автор {author or 'missing'!r} != {POLICY_PR_AUTHOR}"
    title = str(pull.get("title") or "")
    if POLICY_PR_TITLE_RE.match(title) is None:
        return (
            "title не в точном формате "
            f"{AUTO_CHANNEL_MARKER} <channel>: policy для <owner/repo>#<pr>"
        )
    if pull.get("draft"):
        return "draft"
    return ""


def self_channel_problems(
    policy: mdm.ChannelPolicy, *, pr: int, head_ref: str
) -> list[str]:
    """Расхождения self-канала policy-PR со строгой формой (пусто = валиден).

    Форма -- ровно то, что генерирует ``channel_gen self``: self-repository,
    номер policy-PR, base main, head_ref ветки, enabled, native checks
    репозитория (test) и два policy-файла в allowed_paths.
    """
    problems: list[str] = []
    if not same_repo(policy.repository, MANAGE_REPO):
        problems.append(f"repository={policy.repository!r}")
    if policy.pr != pr:
        problems.append(f"pr={policy.pr}")
    if policy.base_ref != DEFAULT_BRANCH:
        problems.append(f"base_ref={policy.base_ref!r}")
    if policy.head_ref != head_ref:
        problems.append(f"head_ref={policy.head_ref!r}")
    if not policy.enabled:
        problems.append("enabled=false")
    native = cg.NATIVE_CHECKS.get(MANAGE_REPO, ())
    if tuple(policy.native_checks) != native:
        problems.append(f"native_checks={list(policy.native_checks)!r}")
    if (
        policy.allowed_paths is None
        or tuple(policy.allowed_paths) != cg.POLICY_PR_PATHS
    ):
        problems.append(f"allowed_paths={policy.allowed_paths!r}")
    return problems


def policy_pr_self_channel(
    gh_read: Any, pull: Mapping[str, Any]
) -> tuple[mdm.ChannelPolicy | None, dict[str, Any], str]:
    """Единственный валидный self-канал policy-PR из ветки на exact head.

    ``(policy, document, reason)``; документ возвращается, чтобы вызывающий
    сверил ветку с main без повторного чтения. ``(None, {}, reason)`` --
    канал отсутствует/дублируется/невалиден: dispatch по догадке запрещён
    (lifecycle #217 обновит ветку своим прогоном).
    """
    number = pull.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        return None, {}, "номер PR некорректен"
    head = pull.get("head") if isinstance(pull.get("head"), dict) else {}
    branch = str(head.get("ref") or "")
    sha = str(head.get("sha") or "")
    if not mdm.SHA_RE.fullmatch(sha):
        return None, {}, "head SHA не exact 40-hex"
    try:
        document = _policy_document(gh_read, MANAGE_REPO, sha)
    except (GitHubError, MergeTrainError) as exc:
        return None, {}, f"policy ветки не читается: {exc}"
    matches: list[mdm.ChannelPolicy] = []
    for channel_id, entry in document.items():
        if not isinstance(entry, dict):
            return None, {}, f"policy ветки: запись {channel_id!r} не mapping"
        try:
            policy = mdm._validate_channel(str(channel_id), entry)
        except mdm.ManualDevMergeError as exc:
            return None, {}, f"policy ветки: запись {channel_id!r} невалидна: {exc}"
        if (
            same_repo(policy.repository, MANAGE_REPO)
            and policy.pr == number
        ):
            matches.append(policy)
    if not matches:
        return None, {}, "self-канал отсутствует в policy ветки"
    if len(matches) > 1:
        return None, {}, f"self-канал дублируется: {len(matches)} записей"
    problems = self_channel_problems(matches[0], pr=number, head_ref=branch)
    if problems:
        return None, {}, "self-канал невалиден: " + "; ".join(problems)
    return matches[0], document, ""


def policy_pr_entry(document: Mapping[str, Any], pr: int) -> str | None:
    """channel_id self-записи этого PR в policy-документе; None = записи нет.

    Сопоставление по repository+pr, а не по id: self-канал мог быть добавлен
    в main под другим id, и тогда вести его должен обычный путь train'а.
    """
    for channel_id, entry in document.items():
        if not isinstance(entry, dict):
            continue
        if (
            same_repo(str(entry.get("repository") or ""), MANAGE_REPO)
            and entry.get("pr") == pr
        ):
            return str(channel_id)
    return None


def policy_pr_block_reason(
    candidate: PolicyPrCandidate,
    *,
    history: RunHistory,
    runs: list[dict[str, Any]],
) -> str:
    """Идемпотентность: merger уже запускался/идёт на этот exact SHA?

    Персистентный след -- DispatchRecord из result-artifact'ов merger'ов
    (RunHistory каждый тик строится заново из runs истории). Run-name SHA
    закрывает окно, когда run завершился, а artifact ещё не прочитан/истёк;
    active run по channel_id -- гонку двух train-прогонов. Новый head SHA
    начинается с чистого листа.
    """
    sha = candidate.head_sha
    for run in runs:
        run_id = _run_int_id(run)
        if parse_run_sha(run) == sha:
            return (
                f"merger run {run_id} уже существует для {sha[:12]} "
                f"(status={run.get('status') or 'missing'})"
            )
        if (
            str(run.get("status") or "") in ACTIVE_STATUSES
            and parse_run_channel(run) == candidate.channel_id
        ):
            return (
                f"merger run {run_id} уже active для канала "
                f"{candidate.channel_id}"
            )
    for record in history.for_sha(sha):
        if record.channel_id and record.channel_id != candidate.channel_id:
            continue
        return (
            f"DispatchRecord: run {record.run_id} уже был на {sha[:12]} "
            f"(conclusion={record.conclusion or 'missing'})"
        )
    return ""


# mergeable_state policy-PR, при котором bootstrap НЕ диспатчит merger в
# этом тике: dirty/unknown/missing -- транзиентный ответ GitHub (пересчёт
# mergeability после force-push/rebuild) или неполный payload.  Выровнено с
# merger'ом (MERGEABLE_UNKNOWN_RETRIES/MERGEABLE_DIRTY_RETRIES): train не
# тратит dispatch в окно, когда merger заведомо упадёт в «PR не mergeable».
# clean/unstable/blocked (и прочие явные состояния) идут прежним путём --
# все merge-гейты остаются в merger'е.
POLICY_PR_BOOTSTRAP_TRANSIENT_STATES = frozenset({"dirty", "unknown"})
# Лейбл confirmed-issue fah-core (unconfirmed.labels.confirmed в fah.core
# конфиге; маркер issue -- ``<!-- unconfirmed:<repo>#<pr>:<head>:<class> -->``).
POLICY_PR_BOOTSTRAP_CONFIRMED_LABEL = "confirmed"
# Граница страниц списка confirmed-issue за один тик (bounded).
POLICY_PR_BOOTSTRAP_CONFIRMED_ISSUE_PAGES = 3
# Строгий разбор маркера unconfirmed-issue (формат fah-core
# scripts/unconfirmed_issue.py: MARKER_RE).
POLICY_PR_BOOTSTRAP_UNCONFIRMED_MARKER_RE = re.compile(
    r"<!--\s*unconfirmed:([^\s<>]+)\s*-->"
)


def _policy_pr_mergeability(
    gh_read: Any, api: "cg.ApiCache", pr: int
) -> tuple[str, str]:
    """(mergeable_state, problem) свежего detail-запроса PR для bootstrap.

    ``problem`` непуст, если PR не читается или payload не mapping: bootstrap
    fail-closed откладывает dispatch до следующего тика.  Пустой state при
    отсутствии/None ``mergeable`` трактуется как missing (дефер).
    """
    try:
        pull = cg.get_pull(api, MANAGE_REPO, pr)
    except (GitHubError, cg.ChannelGenError) as exc:
        return "", str(exc)
    return str(pull.get("mergeable_state") or "").strip(), ""


def _policy_pr_required_checks(
    gh_read: Any,
    policy: mdm.ChannelPolicy,
    *,
    protection_gh: Any | None,
    protection_cache: dict[tuple[str, str], tuple[str, ...] | None],
) -> tuple[tuple[str, ...], str]:
    """Required-контексты policy-PR из того же источника, что у гейтов.

    Live branch protection читается общим ``required_status_contexts``
    (administration: read клиент ``protection_gh``, как в producer-гейте);
    к ним добавляются ``policy.native_checks`` -- ровно то поле, по которому
    merger (``native_check_verdict``) требует native check на exact SHA.
    Недоступная protection (401/403) не выдумывает контексты: остаются
    native_checks политики (fail-closed, без хардкода имён).
    """
    contexts = required_status_contexts(
        gh_read, policy, protection_cache, protection_gh=protection_gh
    )
    required: list[str] = []
    source = "native_checks"
    if contexts:
        for name in contexts:
            if name and name not in required:
                required.append(name)
        source = "branch protection + native_checks"
    for name in policy.native_checks:
        if name and name not in required:
            required.append(name)
    return tuple(required), source


def _policy_pr_checks_status(
    gh_read: Any,
    api: "cg.ApiCache",
    policy: mdm.ChannelPolicy,
    head_sha: str,
    *,
    protection_gh: Any | None,
    protection_cache: dict[tuple[str, str], tuple[str, ...] | None],
) -> tuple[bool, str]:
    """(все required checks completed/success?, причина дефера).

    Один список check-runs на exact head (``cg.list_check_runs``, кэш ApiCache)
    плюс, только если часть required-контекстов не нашлась среди check-runs,
    один запрос commit statuses (``latest_status_contexts``). Любая ошибка
    чтения -- False (fail-closed дефер до следующего тика). Pending /
    in_progress / failure / missing -- тоже дефер: merger упал бы на этом
    head в native checks и downstream завёл бы unconfirmed issue.
    """
    try:
        required, source = _policy_pr_required_checks(
            gh_read,
            policy,
            protection_gh=protection_gh,
            protection_cache=protection_cache,
        )
    except (GitHubError, MergeTrainError, mdm.ManualDevMergeError) as exc:
        return False, f"required checks не читаются: {exc}"
    if not required:
        return False, "required checks пусты -- bootstrap отложен (fail-closed)"
    try:
        raw_runs = cg.list_check_runs(api, policy.repository, head_sha)
    except (GitHubError, cg.ChannelGenError) as exc:
        return False, f"check-runs policy-PR не читаются: {exc}"
    latest = cg.latest_checks(
        [
            run
            for run in raw_runs
            if str(run.get("head_sha") or "") == head_sha
        ]
    )
    statuses: dict[str, str] | None = None
    unsatisfied: list[str] = []
    for name in required:
        run = latest.get(name)
        if run is not None:
            state = cg.check_status(run)
            if state != "success":
                unsatisfied.append(f"{name} ({state})")
            continue
        if statuses is None:
            try:
                statuses = latest_status_contexts(
                    gh_read, policy.repository, head_sha
                )
            except (GitHubError, MergeTrainError) as exc:
                return False, f"commit statuses policy-PR не читаются: {exc}"
        context_state = statuses.get(name)
        if context_state is not None:
            if context_state.casefold() != "success":
                unsatisfied.append(f"{name} ({context_state or 'missing'})")
            continue
        unsatisfied.append(f"{name} (missing)")
    if unsatisfied:
        shown = ", ".join(unsatisfied[:8])
        if len(unsatisfied) > 8:
            shown += f"; ... ещё {len(unsatisfied) - 8}"
        return False, (
            f"required checks не completed/success ({source}): {shown}"
        )
    return True, ""


def _policy_pr_confirmed_issue(
    gh_read: Any, pr: int, head_sha: str
) -> tuple[bool, str]:
    """Есть ли в fah-core open CONFIRMED unconfirmed-issue для этого PR.

    Ищем open issue с лейблом ``confirmed`` в core-репозитории и валидным
    маркером ``<!-- unconfirmed:<repo>#<pr>:<marker-head>:<class> -->`` с
    точным совпадением ``repo#pr`` и непустым class. Совпадение ``marker-head``
    с live head PR НЕ требуется: lifecycle auto-channel постоянно пересобирает
    policy-PR (merge main / self-channel / rebuild = force-push), поэтому head
    в маркере почти всегда уже устарел. Ревьюер подтверждает класс сбоя
    контура (unconfirmed issue остаётся open с лейблом ``confirmed``), а не
    конкретный коммит; policy-PR пересобирается автоматически. Живой факт
    02.01: у всех open confirmed-ишью маркер на старом head, и строгое
    равенство делало unblock мёртвым. Любой сбой чтения (включая 403/404
    чужого репо) или неожиданный payload -- False: bootstrap сохраняет
    прежний skip по лейблу (fail-closed). Лейблы PR не мутируются.
    """
    if isinstance(pr, bool) or not isinstance(pr, int) or pr <= 0:
        return False, "номер PR некорректен -- confirmed-issue не проверить"
    live_head = str(head_sha or "").strip()
    core_repo = canonical_repo("core")
    target_ref = f"{MANAGE_REPO}#{pr}"
    listed: list[Any] = []
    for page in range(1, POLICY_PR_BOOTSTRAP_CONFIRMED_ISSUE_PAGES + 1):
        query = urllib.parse.urlencode(
            {
                "state": "open",
                "labels": POLICY_PR_BOOTSTRAP_CONFIRMED_LABEL,
                "per_page": "100",
                "page": str(page),
            }
        )
        try:
            data = gh_read.get(f"/repos/{core_repo}/issues?{query}")
        except Exception as exc:  # noqa: BLE001 -- fail-closed на любом сбое чтения
            return (
                False,
                "confirmed unconfirmed-issues не читаются "
                f"({type(exc).__name__}) -- skip по лейблу как раньше "
                "(fail-closed)",
            )
        if not isinstance(data, list):
            return (
                False,
                "confirmed unconfirmed-issues: неожиданный ответ API -- "
                "skip по лейблу как раньше (fail-closed)",
            )
        listed.extend(data)
        if len(data) < 100:
            break
    for issue in listed:
        if not isinstance(issue, dict) or issue.get("pull_request"):
            continue
        if str(issue.get("state") or "").casefold() != "open":
            continue
        labels = mdm.pr_label_names(issue)
        if labels is None:
            continue
        if not any(
            label.casefold() == POLICY_PR_BOOTSTRAP_CONFIRMED_LABEL.casefold()
            for label in labels
        ):
            continue
        body = str(issue.get("body") or "")
        for inner in POLICY_PR_BOOTSTRAP_UNCONFIRMED_MARKER_RE.findall(body):
            parts = inner.split(":")
            if len(parts) != 3:
                continue
            ref, marker_head, error_class = parts
            if ref.casefold() != target_ref.casefold():
                continue
            if not marker_head.strip() or not error_class.strip():
                continue
            number = issue.get("number")
            issue_ref = f"#{number}" if isinstance(number, int) else "?"
            return (
                True,
                f"confirmed unconfirmed-issue {issue_ref} для PR#{pr} "
                f"(marker={marker_head[:8]}, live={live_head[:8] or 'missing'}"
                f", class={error_class.strip()}) — bootstrap не скипает "
                "по лейблу",
            )
    return (
        False,
        "подтверждённого unconfirmed-issue для этого PR нет -- "
        "skip по лейблу как раньше (fail-closed)",
    )


@dataclass(frozen=True)
class BootstrapPlan:
    """Read-only план bootstrap'а + выбранный decision (не в JSON плана)."""

    plan: dict[str, Any]
    decision: Decision | None = None
    policy: mdm.ChannelPolicy | None = None


def plan_policy_pr_bootstrap(
    gh_read: Any,
    *,
    history: RunHistory,
    runs: list[dict[str, Any]],
    lane_remaining: int,
    env: Mapping[str, str] | None = None,
    protection_gh: Any | None = None,
    protection_cache: dict[tuple[str, str], tuple[str, ...] | None] | None = None,
) -> BootstrapPlan:
    """Один готовый к dispatch policy-PR (read-only, ничего не мутирует).

    Не больше одного кандидата за тик: merger-очередь полосы последовательная,
    второй dispatch того же момента только встал бы в очередь. Порядок --
    номер PR по возрастанию (сначала старейший). Любая ошибка чтения --
    skip с причиной, а не догадка и не падение train'а.
    """
    enabled, reason = policy_pr_bootstrap_flag(env)
    plan: dict[str, Any] = {
        "enabled": enabled,
        "reason": reason,
        "open_policy_prs": [],
        "skipped": [],
        "selected": None,
        "dispatched": None,
        "unconfirmed_confirmed": [],
    }
    if not enabled:
        return BootstrapPlan(plan)
    if protection_cache is None:
        protection_cache = {}
    api = cg.ApiCache(gh_read)
    try:
        pulls = cg.list_open_pulls(api, MANAGE_REPO)
    except (GitHubError, cg.ChannelGenError) as exc:
        plan["reason"] = f"открытые PR не читаются: {exc}"
        return BootstrapPlan(plan)
    policy_prs = [
        pull
        for pull in pulls
        if isinstance(pull, dict) and not policy_pr_shape_problem(pull)
    ]
    plan["open_policy_prs"] = sorted(
        int(pull["number"]) for pull in policy_prs
    )
    if lane_remaining <= 0:
        plan["reason"] = (
            f"lane {MANAGE_REPO} занята merger-очередью -- bootstrap ждёт"
        )
        return BootstrapPlan(plan)
    main_document: dict[str, Any] = {}
    if policy_prs:
        try:
            main_document = _policy_document(
                gh_read, MANAGE_REPO, DEFAULT_BRANCH
            )
        except (GitHubError, MergeTrainError) as exc:
            plan["reason"] = f"policy main не читается: {exc}"
            return BootstrapPlan(plan)
    unconfirmed_label = mdm.pr_unconfirmed_label(prefix="merge_train")
    for pull in sorted(policy_prs, key=lambda item: int(item["number"])):
        number = int(pull["number"])
        # Unconfirmed-лейбл: bootstrap пропускает PR на ВЫБОРЕ, а не тратит
        # цикл на TOCTOU-отмену уже выбранного dispatch'а (live-кейс 31.12:
        # policy-PR #758 с лейблом оставался первым в очереди, и каждый тик
        # выбирал именно его -- остальные policy-PR не доходили).
        labeled = mdm.pr_has_unconfirmed_label(pull, unconfirmed_label)
        if labeled is None:
            plan["skipped"].append(
                {
                    "pr": number,
                    "reason": "labels PR не распознаны -- bootstrap отложен (fail-closed)",
                }
            )
            continue
        confirmed_issue = ""
        if labeled:
            # Исключение из skip по лейблу: в fah-core есть open confirmed
            # unconfirmed-issue ровно на этот PR/head -- ревьюер уже подтвердил
            # проблему, и bootstrap не должен ждать снятия ярлыка PR (его не
            # снимает confirm-переход). Нет/не читается -- прежний skip
            # (fail-closed).
            head_info = (
                pull.get("head") if isinstance(pull.get("head"), dict) else {}
            )
            confirmed, confirmed_reason = _policy_pr_confirmed_issue(
                gh_read, number, str(head_info.get("sha") or "")
            )
            if confirmed:
                confirmed_issue = confirmed_reason
                plan["unconfirmed_confirmed"].append(
                    {"pr": number, "reason": confirmed_reason}
                )
            else:
                plan["skipped"].append(
                    {
                        "pr": number,
                        "reason": (
                            f"PR помечен {unconfirmed_label}: bootstrap "
                            "отложен до снятия (unconfirmed issue); "
                            f"{confirmed_reason}"
                        ),
                    }
                )
                continue
        policy, branch_document, problem = policy_pr_self_channel(gh_read, pull)
        if policy is None:
            plan["skipped"].append({"pr": number, "reason": problem})
            continue
        if policy_pr_entry(main_document, number) is not None:
            # Канал уже в main: его ведёт обычная оценка каналов (со всеми
            # retry/cached-reject правилами). Bootstrap -- только для
            # branch-only self-канала, иначе он обходил бы их.
            plan["skipped"].append(
                {
                    "pr": number,
                    "reason": "канал уже есть в policy main -- обычный путь",
                }
            )
            continue
        head = pull.get("head") if isinstance(pull.get("head"), dict) else {}
        divergence = _policy_document_divergence(
            gh_read,
            main_document,
            branch_document,
            policy_ref=str(head.get("ref") or ""),
            policy_ref_sha=str(head.get("sha") or ""),
        )
        if divergence:
            # Ветка -- снимок main на момент создания PR. Merger сверяет
            # документ с main (с оглядкой на merge-base) и отклонит
            # устаревший снимок, поэтому dispatch только сжёг бы run:
            # lifecycle обновит ветку, новый head начнёт заново. Не первый в
            # очереди PR не должен занимать слот.
            shown = "; ".join(divergence[:8])
            if len(divergence) > 8:
                shown += f"; ... ещё {len(divergence) - 8}"
            plan["skipped"].append(
                {
                    "pr": number,
                    "reason": (
                        "policy ветки расходится с main (merger отклонит "
                        "policy_ref): " + shown
                    ),
                }
            )
            continue
        candidate = PolicyPrCandidate(
            pr=number,
            head_ref=str(head.get("ref") or ""),
            head_sha=str(head.get("sha") or ""),
            channel_id=policy.channel_id,
            policy=policy,
        )
        block = policy_pr_block_reason(candidate, history=history, runs=runs)
        if block:
            plan["skipped"].append({"pr": number, "reason": block})
            continue
        # Свежая проверка mergeability policy-PR перед dispatch'ем: список
        # открытых PR (list payload) не несёт mergeable_state, а после
        # force-push/rebuild ветки (train lifecycle) GitHub асинхронно
        # пересчитывает mergeability и несколько секунд отдаёт dirty/unknown.
        # Dispatch в это окно мгновенно падает в merger'е («PR не mergeable»)
        # и downstream заводит unconfirmed issue.  bounded: detail-запрос
        # только для PR, уже дошедшего до выбора на dispatch.  Next tick
        # повторит естественно; clean/unstable/blocked -- как раньше.
        merge_state, merge_problem = _policy_pr_mergeability(
            gh_read, api, number
        )
        if (
            merge_problem
            or not merge_state
            or merge_state in POLICY_PR_BOOTSTRAP_TRANSIENT_STATES
        ):
            reason = (
                f"mergeable_state={merge_state or 'missing'}: bootstrap "
                "отложен до пересчёта mergeability (dirty/unknown)"
                if not merge_problem
                else f"PR не читается для проверки mergeability: {merge_problem}"
            )
            plan["skipped"].append({"pr": number, "reason": reason})
            continue
        # Required checks на exact head policy-PR: если native/required
        # контексты ещё in_progress/pending/queued, отсутствуют или упали,
        # merger мгновенно отклонит dispatch («native check ... неуспешен
        # (in_progress/none)») и downstream заведёт unconfirmed issue.
        # Bootstrap откладывает dispatch на следующий тик (fail-closed).
        # bounded: один список check-runs (+ один запрос statuses, только
        # если required-контекст не нашёлся среди check-runs).
        checks_ok, checks_reason = _policy_pr_checks_status(
            gh_read,
            api,
            candidate.policy,
            candidate.head_sha,
            protection_gh=protection_gh,
            protection_cache=protection_cache,
        )
        if not checks_ok:
            plan["skipped"].append(
                {
                    "pr": number,
                    "reason": f"{checks_reason}: bootstrap отложен до "
                    "завершения required checks",
                }
            )
            continue
        decision_reason = (
            "policy-PR bootstrap: self-канал есть только в ветке, "
            "main-манифест его не содержит"
        )
        if confirmed_issue:
            decision_reason += f"; {confirmed_issue}"
        decision = Decision(
            channel_id=candidate.channel_id,
            action="dispatch_merger",
            reason=decision_reason,
            repository=MANAGE_REPO,
            pr=candidate.pr,
            head_sha=candidate.head_sha,
            dispatch_ref=DEFAULT_BRANCH,
            policy_ref=candidate.head_ref,
        )
        plan["selected"] = candidate.as_dict()
        return BootstrapPlan(plan, decision, policy)
    plan["reason"] = (
        "нет policy-PR, готового к bootstrap"
        if not plan["skipped"]
        else "все открытые policy-PR пропущены (см. skipped)"
    )
    return BootstrapPlan(plan)


# ------------------------------------------------------------------ actions
def dispatch_merger(
    gh: Any,
    gh_read: Any,
    repo: str,
    decision: Decision,
    *,
    lane_limit: int = DEFAULT_LANE_CONCURRENCY,
) -> dict[str, Any]:
    """Ровно один workflow_dispatch; перед ним повторно проверяются lane и канал.

    ``gh`` -- App-клиент (единственный POST), ``gh_read`` -- GITHUB_TOKEN для
    чтения runs. Возвращает ``previous_run_ids`` для ``--wait``: это run'ы,
    уже известные на момент dispatch'а, поэтому новый run отличим от старых.

    Повторная проверка -- только по СВОЕЙ lane канала: активность в других
    полосах не мешает (они идут параллельно), а активный run без
    распознаваемого lane по-прежнему блокирует все. ``lane_limit`` --
    декларированный лимит одновременных dispatch'ей полосы (default 1):
    при 2 один active run в lane не отменяет второй dispatch на ДРУГОЙ PR.

    Дедуп по channel_id: если для этого канала уже есть active
    (queued/in_progress/...) run merger'а, dispatch не делается -- даже при
    свободной ёмкости lane. Проверка идёт по тому же runs-снимку
    непосредственно перед POST, чтобы окно гонки было минимальным.
    """
    lane = str(decision.repository or "").strip()
    if not lane:
        return {
            "dispatched": False,
            "reason": "lane пуст: repository канала неизвестен — dispatch отменён",
        }
    runs, complete = list_active_workflow_runs(
        gh_read, repo, MERGER_WORKFLOW_FILE
    )
    occupancy = lane_occupancy(runs, truncated=not complete)
    if occupancy.is_busy(lane, limit=lane_limit):
        return {
            "dispatched": False,
            "busy": True,
            "reason": lane_busy_reason(lane, occupancy) + " — dispatch отменён",
        }
    channel_run_ids = channel_occupancy(runs).get(decision.channel_id, ())
    if channel_run_ids:
        reason = (
            f"перед dispatch: канал {decision.channel_id} уже имеет active "
            "merger run(s) "
            + ", ".join(str(run_id) for run_id in channel_run_ids)
            + " — dispatch отменён"
        )
        print(f"merge_train: {reason}", file=sys.stderr)
        return {"dispatched": False, "busy": True, "reason": reason}
    previous_run_ids = sorted(
        _run_int_id(run) for run in runs if _run_int_id(run) > 0
    )
    policy_ref = str(decision.policy_ref or "").strip() or MERGER_WORKFLOW_REF
    gh.post(
        f"/repos/{repo}/actions/workflows/{MERGER_WORKFLOW_FILE}/dispatches",
        {
            # Всегда main: ветка никогда не даёт исполняемый workflow/скрипт.
            "ref": decision.dispatch_ref,
            "inputs": {
                "channel_id": decision.channel_id,
                "expected_head_sha": decision.head_sha,
                # Полоса merger'а = repository канала; для self-канала это
                # repository, а не head_ref (policy_ref лишь откуда читается
                # policy как данные).
                "lane": lane,
                # Для self-канала -- ветка policy-PR, иначе main. Merger
                # сверяет запись канала с main до любых мутаций.
                "policy_ref": policy_ref,
            },
        },
    )
    return {
        "dispatched": True,
        "kind": "merger",
        "channel_id": decision.channel_id,
        "lane": lane,
        "policy_ref": policy_ref,
        "head_sha": decision.head_sha,
        "ref": decision.dispatch_ref,
        "previous_run_ids": previous_run_ids,
    }


def dispatch_auto_meta_review(gh: Any, entry: Mapping[str, Any]) -> dict[str, Any]:
    """Запустить meta-review для PR без канала (exact SHA, manual-channel).

    Ровно тот же payload, что шлёт merger для существующих каналов
    (``mdm.dispatch_meta_review``); вердикт публикует независимый
    ревьюер — train сам себе approve не выдаёт. Перед POST вызывающий
    код (plan) уже проверил candidate: open/non-draft/base/mergeable/
    native success на этом head; здесь только dispatch.
    """
    policy = mdm.ChannelPolicy(
        channel_id=str(entry["channel_id"]),
        enabled=False,
        repository=str(entry["repository"]),
        base_ref=DEFAULT_BRANCH,
        head_ref=str(entry.get("head_ref") or ""),
        pr=int(entry["pr"]),
        native_checks=(),
        issue=None,
        issue_repo=None,
        allowed_paths=None,
    )
    try:
        mdm.dispatch_meta_review(gh, policy, str(entry["head_sha"]))
    except Exception as exc:  # noqa: BLE001 -- fail-closed, но не падать
        # ManualDevMergeError оборачивает GitHubError в __cause__ и теряет
        # тело ответа; достаём его, иначе 403/422 недиагностируемы по логу.
        cause = getattr(exc, "__cause__", None)
        detail = f"{exc}"
        body = str(getattr(cause, "body", "") or "").strip()
        if body:
            detail = f"{detail} | cause: {body[:300]}"
        return {
            "dispatched": False,
            "reason": f"meta-review dispatch не удался: {detail}",
        }
    return {"dispatched": True}


def dispatch_producer(gh: Any, decision: Decision) -> dict[str, Any]:
    """Ровно один workflow_dispatch trusted producer'а (не merger).

    ``gh`` -- App-клиент: это единственная мутация, GET'ы сюда не входят.

    Producer -- это verify-workflow САМОГО репозитория канала (mapping
    ``PRODUCERS`` ключуется repository канала); запуск чужих workflow
    запрещён: несовпадение репозитория -- fail-closed без dispatch'а.
    """
    spec = decision.producer.spec if decision.producer is not None else None
    if spec is None:
        return {
            "dispatched": False,
            "reason": "producer mapping отсутствует",
        }
    if spec.repository.casefold() != decision.repository.casefold():
        raise MergeTrainError(
            "producer repository не совпадает с repository канала: "
            f"{spec.repository!r} != {decision.repository!r}"
        )
    inputs = spec.inputs(decision.pr, decision.head_sha)
    if not all(isinstance(value, str) for value in inputs.values()):
        raise MergeTrainError("producer inputs обязаны быть строками")
    gh.post(
        f"/repos/{spec.repository}/actions/workflows/{spec.workflow}/dispatches",
        {"ref": spec.ref, "inputs": inputs},
    )
    print(
        f"merge_train: dispatched producer {spec.workflow} for "
        f"{decision.channel_id} @ {decision.head_sha}",
        file=sys.stderr,
    )
    return {
        "dispatched": True,
        "kind": "producer",
        "repository": spec.repository,
        "workflow": spec.workflow,
        "ref": spec.ref,
        "channel_id": decision.channel_id,
        "head_sha": decision.head_sha,
        "inputs": inputs,
        "stage": decision.stage,
        "attempt": decision.attempt,
        "cap": decision.cap,
    }


def rerun_native_run(gh: Any, decision: Decision) -> dict[str, Any]:
    """Ровно один POST ``rerun-failed-jobs`` для retryable native check.

    ``gh`` -- App-клиент (actions: write). Rerun разрешён только для
    conclusion'ов из политики (cancelled/timed_out/startup_failure), а не для
    ``failure``: детерминированный провал повтор не исправит.
    """
    if decision.rerun_run_id <= 0:
        return {
            "dispatched": False,
            "reason": "rerun native: workflow run id не распознан",
        }
    gh.post(
        f"/repos/{decision.repository}/actions/runs/"
        f"{decision.rerun_run_id}/rerun-failed-jobs",
        None,
    )
    print(
        "merge_train: rerun-failed-jobs "
        f"{decision.repository} run {decision.rerun_run_id} "
        f"({decision.rerun_check}, class={decision.retry_class})",
        file=sys.stderr,
    )
    return {
        "dispatched": True,
        "kind": "native_rerun",
        "channel_id": decision.channel_id,
        "repository": decision.repository,
        "run_id": decision.rerun_run_id,
        "check": decision.rerun_check,
        "head_sha": decision.head_sha,
        "stage": decision.stage,
        "attempt": decision.attempt,
        "cap": decision.cap,
    }


def wait_for_merger_run(
    gh_read: Any,
    repo: str,
    *,
    previous_run_ids: set[int],
    timeout: float,
    poll: float,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Дождаться terminal-состояния нового run'а (или timeout)."""
    deadline = clock() + max(0.0, timeout)
    while True:
        runs, _ = list_workflow_runs(
            gh_read, repo, MERGER_WORKFLOW_FILE, max_runs=10
        )
        fresh = [
            run
            for run in runs
            if _run_int_id(run) > 0 and _run_int_id(run) not in previous_run_ids
        ]
        if fresh:
            run = max(fresh, key=_run_int_id)
            if str(run.get("status") or "") == "completed":
                return {
                    "run_id": _run_int_id(run),
                    "status": str(run.get("status") or ""),
                    "conclusion": str(run.get("conclusion") or ""),
                    "html_url": str(run.get("html_url") or ""),
                }
        if clock() >= deadline:
            return {"timeout": True, "reason": "timeout ожидания merger run"}
        sleep(max(0.01, poll))


# --------------------------------------------------------------------- main
def _parse_app_id(raw: Any, *, flag: str) -> int:
    text = str(raw or "").strip()
    if not text:
        return 0
    try:
        value = int(text, 10)
    except ValueError as exc:
        raise MergeTrainError(f"{flag}: не число: {raw!r}") from exc
    if value <= 0:
        raise MergeTrainError(f"{flag}: должен быть положительным App ID")
    return value


def _trigger_sha(gh_read: Any, repo: str, event: EventContext) -> str:
    """expected_head_sha завершившегося merger run'а (best-effort artifact)."""
    if event.run_id <= 0:
        return ""
    result = run_result(
        gh_read,
        repo,
        {
            "id": event.run_id,
            "status": event.status or "completed",
            "conclusion": event.conclusion,
        },
    )
    head_sha = str((result or {}).get("expected_head_sha") or "")
    return head_sha if mdm.SHA_RE.fullmatch(head_sha) else ""


def run_train(
    gh: Any,
    gh_read: Any,
    args: argparse.Namespace,
    event: EventContext,
    mode: str,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    protection_gh: Any | None = None,
) -> int:
    """Один цикл train'а.

    ``gh`` -- App-клиент (только POST dispatch'ей), ``gh_read`` -- workflow
    ``GITHUB_TOKEN`` (все GET'ы), ``protection_gh`` -- read-only App-клиент
    administration: read для branch protection (единственное чтение,
    которое GITHUB_TOKEN не может обслужить). Смешивать клиентов нельзя:
    App не имеет checks/statuses, а GITHUB_TOKEN не имеет actions: write.
    """
    lane_concurrency = merger_lane_concurrency()
    retry = retry_policy()
    plan: dict[str, Any] = {
        "mode": mode,
        "event": event.as_dict(),
        "exclude_head_sha": "",
        "operator_gate": {},
        "lane_concurrency": lane_concurrency,
        # Legacy-поле сохранено для прежних потребителей плана; источник --
        # общий merger-attempt cap (см. retry_policy).
        "max_unavailable_retries": retry.max_merger_attempts,
        "retry_policy": retry.as_dict(),
        "busy_lanes": [],
        "lanes_blocked_all": False,
        "active_merger_run_ids": [],
        "free_lanes": [],
        "lane_capacity": {},
        "snap": {
            "used": False,
            "reason": "не оценивалось",
            "order": [],
            "expected": {},
        },
        "auto_channels": {
            "enabled": False,
            "reason": "не оценивалось",
            "repositories": [],
            "proposed": [],
            "skipped": [],
        },
        "decisions": [],
        "selected": [],
        "dispatched": None,
        "waited": None,
    }

    def emit() -> None:
        if args.out:
            Path(args.out).write_text(
                json.dumps(plan, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        print(json.dumps(plan, ensure_ascii=False, indent=2))

    if event.ignored:
        plan["reason"] = (
            f"workflow_run от {event.workflow_name or event.workflow_path or 'unknown'} "
            "игнорируется: train реагирует только на завершение "
            f"{MERGER_WORKFLOW_NAME} и heartbeat {CI_WORKFLOW_NAME}"
        )
        emit()
        return 0
    if event.name == "workflow_run":
        if event.status != "completed" or not event.conclusion:
            plan["reason"] = (
                f"workflow_run не terminal (status={event.status or 'missing'}, "
                f"conclusion={event.conclusion or 'missing'})"
            )
            emit()
            return 0

    operator = str(args.merger_operator or "").strip()
    dispatch_actor = str(args.dispatch_actor or "").strip()
    compatible = operator_gate_compatible(operator, dispatch_actor)
    plan["operator_gate"] = {
        "merger_operator": operator,
        "dispatch_actor": dispatch_actor,
        "merger_bot_actor": MERGER_BOT_ACTOR,
        "compatible": compatible,
    }
    if not compatible and mode == "apply":
        plan["reason"] = (
            f"operator gate merger'а не пропустит dispatcher: "
            f"HARNESS_OPERATOR={operator!r}, actor dispatch={dispatch_actor!r}; "
            f"нужен ровно trusted bot {MERGER_BOT_ACTOR!r} (merge-train "
            "диспатчит App-токеном, workflow обязан передать '<app-slug>[bot]', "
            "а не github.actor или статичное имя) либо точное совпадение "
            "HARNESS_OPERATOR с actor'ом."
        )
        print(f"merge_train: {plan['reason']}", file=sys.stderr)
        emit()
        return 1
    if not compatible:
        print(
            "merge_train: WARNING operator gate merger'а не пропустит "
            f"dispatcher ({operator!r} != {dispatch_actor!r}); dry-run продолжает план",
            file=sys.stderr,
        )

    pause_value = args.pause_value
    if pause_value is None:
        pause_value = os.environ.get("HARNESS_PAUSED")
    pause_text = str(pause_value or "").strip().lower()
    if pause_text == "":
        plan["reason"] = (
            "pause state неизвестен: HARNESS_PAUSED не задан — dispatch запрещён"
        )
        emit()
        return 2
    if pause_text == "true":
        plan["reason"] = "HARNESS_PAUSED=true: dispatch запрещён"
        emit()
        return 0
    if pause_text != "false":
        plan["reason"] = f"pause state неизвестен: {pause_value!r}"
        emit()
        return 2

    try:
        channels = load_channels(Path(args.manifest))
        reviewer_app_id = _parse_app_id(
            args.reviewer_app_id, flag="--reviewer-app-id"
        )
        manage_app_id = _parse_app_id(args.manage_app_id, flag="--manage-app-id")
    except (mdm.ManualDevMergeError, MergeTrainError) as exc:
        plan["reason"] = f"конфигурация: {exc}"
        emit()
        return 2

    runs, runs_complete = list_active_workflow_runs(
        gh_read, args.repo, MERGER_WORKFLOW_FILE
    )
    occupancy = lane_occupancy(runs, truncated=not runs_complete)
    plan["busy_lanes"] = sorted(occupancy.lanes)
    plan["lanes_blocked_all"] = occupancy.block_all or occupancy.truncated
    plan["active_merger_run_ids"] = list(occupancy.run_ids)

    if event.name == "workflow_run" and event.is_merger_workflow:
        # Только завершившийся merger run несёт expected_head_sha в artifact'е
        # и требует исключения уже обработанного SHA. Heartbeat `ci` -- просто
        # пробуждение цикла: artifact'а merger'а у него нет.
        exclude = _trigger_sha(gh_read, args.repo, event)
        plan["exclude_head_sha"] = exclude
        if not exclude:
            print(
                "merge_train: WARNING не удалось определить expected_head_sha "
                f"завершившегося run {event.run_id} (artifact недоступен); "
                "полагаемся на cached reject/unavailable и run-history",
                file=sys.stderr,
            )

    history_runs, _ = list_workflow_runs(
        gh_read, args.repo, MERGER_WORKFLOW_FILE, max_runs=args.run_history
    )
    history = RunHistory(
        gh_read, args.repo, history_runs, limit=args.run_history
    )
    # Прогрев индекса: несвязываемые runs (нет/истёк result-artifact) --
    # не молчаливая дыра идемпотентности, а явный warning в логе.
    history.for_sha("")
    if history.unattributed:
        shown = ", ".join(str(run_id) for run_id in history.unattributed[:10])
        print(
            "merge_train: WARNING runs без result-artifact (не связаны с "
            f"expected_head_sha): {shown}",
            file=sys.stderr,
        )

    # Bootstrap policy-PR: self-канал существует только в ветке, поэтому
    # обычная оценка каналов из main-манифеста его не видит. План read-only;
    # сам dispatch -- в фазе действий (и только в apply).
    bootstrap = plan_policy_pr_bootstrap(
        gh_read,
        history=history,
        runs=runs,
        lane_remaining=occupancy.remaining(MANAGE_REPO, lane_concurrency),
        protection_gh=protection_gh,
    )
    plan["bootstrap"] = bootstrap.plan

    channel_ids = sorted(channels)
    if args.limit > 0:
        channel_ids = channel_ids[: args.limit]
    if not channel_ids and bootstrap.decision is None:
        emit()
        return 0
    # Ёмкость цикла по lane = лимит полосы минус уже active runs в ней. Лимит
    # -- декларативная конфигурация (HARNESS_MERGER_LANE_CONCURRENCY, default
    # 1), а не константа: при 1 это прежнее «одна lane -- один dispatch».
    candidate_lanes = {
        channels[channel_id].repository.casefold()
        for channel_id in channel_ids
    }
    lane_capacity = {
        lane: occupancy.remaining(lane, lane_concurrency)
        for lane in candidate_lanes
    }
    plan["lane_capacity"] = dict(sorted(lane_capacity.items()))
    free_lanes = {
        lane for lane, capacity in lane_capacity.items() if capacity > 0
    }
    plan["free_lanes"] = sorted(free_lanes)
    if not free_lanes and bootstrap.decision is None:
        if occupancy.truncated:
            run_ids = ", ".join(str(run_id) for run_id in occupancy.run_ids) or "?"
            plan["reason"] = (
                "список merger runs неполон (лимит страниц API) — нельзя "
                "доказать, что lane свободна; консервативно блокируются все "
                f"lane (видны run(s) {run_ids})"
            )
        elif occupancy.block_all:
            run_ids = ", ".join(str(run_id) for run_id in occupancy.run_ids) or "?"
            plan["reason"] = (
                f"manual-dev-merge уже active (run(s) {run_ids}) без "
                "распознаваемого lane в run-name (старый run) — блокируются "
                "все lane (консервативно)"
            )
        else:
            plan["reason"] = (
                "все lane каналов уже заняты active merger runs: "
                + ", ".join(sorted(occupancy.lanes))
            )
        emit()
        return 0
    dispatch_limit = sum(lane_capacity.values())
    wait_after_dispatch = args.wait or retry.train_wait_after_dispatch
    if wait_after_dispatch:
        # --wait (или HARNESS_TRAIN_WAIT_AFTER_DISPATCH) ждёт terminal-результат
        # каждого dispatch'а: параллелить его нельзя, поэтому wait-режим
        # остаётся строго одним dispatch'ем.
        dispatch_limit = min(dispatch_limit, 1)
    protection_cache: dict[tuple[str, str], tuple[str, ...] | None] = {}
    retry_budget = retry_budget_seconds()
    retry_interval = retry_interval_seconds()
    # Жёсткий дедлайн ВСЕГО цикла (оценка + self-retry), а не только окна
    # ожидания: job timeout-minutes: 30 обязан быть недостижим. Ноль
    # выключает дедлайн (тесты/ручной разбор) -- тогда действует только
    # retry_budget для self-retry, как раньше.
    cycle_budget = cycle_budget_seconds()
    cycle_start = clock()
    cycle_deadline = (
        cycle_start + cycle_budget if cycle_budget > 0 else math.inf
    )
    deadline = min(cycle_start + retry_budget, cycle_deadline)
    retry_rounds = 0
    scan_deferred: list[str] = []
    rate_limit_hit = False
    # GITHUB_TOKEN привязан к repository этого job'а: чужой repository может
    # ответить 403/404. Это не повод валить весь train -- канал пропускается
    # с явной причиной в плане, остальные каналы продолжают обрабатываться.
    # Прочие ошибки (сеть, 5xx) по-прежнему фатальны.
    unreadable: dict[str, str] = {}
    decisions_by_id: dict[str, Decision] = {}

    def evaluate(channel_id: str) -> Decision | None:
        try:
            decision = evaluate_channel(
                gh_read,
                channels[channel_id],
                reviewer_app_id=reviewer_app_id,
                manage_app_id=manage_app_id,
                pause_value=pause_value,
                history=history,
                retry=retry,
                exclude_head_sha=plan["exclude_head_sha"],
                protection_cache=protection_cache,
                pause_fallback_gh=gh,
                allow_unverified_pause=True,
                protection_gh=protection_gh,
            )
        except GitHubError as exc:
            if exc.status == 403 and is_rate_limit_error(exc):
                # Rate-limit 403 -- не «repository недоступен»: один
                # выдержанный backoff в evaluate_with_backoff, затем повтор.
                raise
            if exc.status not in (403, 404):
                raise
            reason = f"{channels[channel_id].repository}: HTTP {exc.status}"
            unreadable[channel_id] = reason
            print(
                "merge_train: WARNING repository недоступен read-токену, "
                f"канал {channel_id} пропущен ({reason})",
                file=sys.stderr,
            )
            return None
        unreadable.pop(channel_id, None)
        return decision

    def evaluate_with_backoff(channel_id: str) -> tuple[Decision | None, bool]:
        """evaluate + backoff на 403/429; ``(decision, rate_limited)``.

        Rate limit -- не ошибка конфигурации: один выдержанный backoff
        (Retry-After, если клиент его отдал, иначе экспонента с капом) вместо
        tight-retry-цикла. Остальные ошибки пробрасываются как прежде.
        Пауза никогда не длиннее оставшегося бюджета цикла.
        """
        try:
            return evaluate(channel_id), False
        except GitHubError as exc:
            if exc.status not in (403, 429):
                raise
            hint = retry_delay_seconds(exc, retry, attempt=retry_rounds)
            previous = decisions_by_id.get(channel_id)
            remaining = max(0.0, deadline - clock())
            explicit = retry_after_seconds(exc)
            wait = min(
                explicit
                if explicit is not None
                else max(retry_interval, hint),
                remaining,
            )
            log_retry_decision(
                channel_id=channel_id,
                pr=channels[channel_id].pr,
                head_sha=previous.head_sha if previous is not None else "",
                stage="api",
                attempt=retry_rounds,
                cap=MAX_RETRY_ROUNDS,
                retry_class=f"http_{exc.status}",
                action=f"backoff {wait:.0f}s",
            )
            if wait > 0:
                sleep(wait)
            return None, True

    report_channel_ids = list(channel_ids)
    # Крупный манифест (прод: сотни enabled-каналов, большинство -- старые
    # merged/closed PR): открытые PR читаются одним списком на repository, и
    # заведомо закрытые/смерженные каналы не сканируются поканальными
    # GET'ами (PR/files/check-runs/statuses/comments). Фильтр fail-open:
    # любая ошибка чтения списка -- оцениваем все каналы как раньше. Гейты не
    # ослабляются: отсутствие PR в списке открытых = PR не open (terminal).
    if len(channel_ids) >= OPEN_PR_FILTER_MIN_CHANNELS:
        open_prs: dict[str, set[int]] = {}
        filter_repos = sorted(
            {
                channels[channel_id].repository
                for channel_id in channel_ids
            }
        )
        filter_ok = True
        for repo in filter_repos:
            numbers: set[int] = set()
            page = 1
            try:
                while page <= MAX_RUN_PAGES:
                    pulls = gh_read.get(
                        f"/repos/{repo}/pulls?state=open&per_page=100&page={page}"
                    ) or []
                    if not isinstance(pulls, list):
                        raise MergeTrainError(
                            "GitHub вернул неожиданный payload открытых PR"
                        )
                    for pull in pulls:
                        if isinstance(pull, dict) and isinstance(
                            pull.get("number"), int
                        ):
                            numbers.add(int(pull["number"]))
                    if len(pulls) < 100:
                        break
                    page += 1
            except (GitHubError, MergeTrainError) as exc:
                print(
                    "merge_train: WARNING список открытых PR недоступен "
                    f"({repo}: {exc}) — оцениваются все каналы",
                    file=sys.stderr,
                )
                filter_ok = False
                break
            open_prs[repo.casefold()] = numbers
        if filter_ok:
            terminal_closed: list[str] = []
            for channel_id in channel_ids:
                policy = channels[channel_id]
                if policy.pr not in open_prs.get(
                    policy.repository.casefold(), set()
                ):
                    terminal_closed.append(channel_id)
            if terminal_closed:
                closed_set = set(terminal_closed)
                for channel_id in terminal_closed:
                    policy = channels[channel_id]
                    decisions_by_id[channel_id] = Decision(
                        channel_id=policy.channel_id,
                        action="skip",
                        reason=(
                            "PR не open: отсутствует в списке открытых PR "
                            f"{policy.repository}#{policy.pr} "
                            "(merged/closed; terminal)"
                        ),
                        repository=policy.repository,
                        pr=policy.pr,
                        terminal=True,
                    )
                channel_ids = [
                    cid for cid in channel_ids if cid not in closed_set
                ]
                plan["scan_filtered_terminal"] = len(terminal_closed)
                print(
                    "merge_train: фильтр открытых PR: пропущено терминальных "
                    f"каналов {len(terminal_closed)}, к оценке {len(channel_ids)}",
                    file=sys.stderr,
                )

    for index, channel_id in enumerate(channel_ids):
        # Жёсткий бюджет цикла: оценка каналов не может съесть job timeout.
        # Оставшиеся каналы не сканируются этим прогоном (deferred): их
        # решения просто не попадают в план, гейты не ослабляются.
        if clock() >= cycle_deadline:
            scan_deferred = channel_ids[index:]
            print(
                "merge_train: WARNING бюджет цикла оценки исчерпан — "
                f"пропущено каналов: {len(scan_deferred)} (deferred до "
                "следующего тика)",
                file=sys.stderr,
            )
            break
        decision, rate_limited = evaluate_with_backoff(channel_id)
        if decision is not None:
            decisions_by_id[channel_id] = decision
        if rate_limited:
            # Одного выдержанного backoff на канал достаточно: продолжать
            # долбить API сотнями оставшихся каналов нельзя -- они уйдут в
            # deferred и повторятся на следующем тике.
            rate_limit_hit = True
            scan_deferred = channel_ids[index + 1:]
            if scan_deferred:
                print(
                    "merge_train: WARNING rate limit на канале "
                    f"{channel_id}: оставшиеся каналы ({len(scan_deferred)}) "
                    "отложены до следующего тика",
                    file=sys.stderr,
                )
            break
    if scan_deferred:
        plan["scan_deferred"] = list(scan_deferred)
    decisions = [
        decisions_by_id[cid]
        for cid in report_channel_ids
        if cid in decisions_by_id
    ]

    # T133(2): авто-каналы -- read-only proposal готовых PR без канала. Флаг
    # off (default) не делает ни одного дополнительного API-вызова; включённый
    # флаг ничего не мутирует и не диспатчит: план лишь несёт policy-драфты,
    # которые применяет отдельный workflow (auto-channel.yml).
    if clock() < cycle_deadline:
        plan["auto_channels"] = plan_auto_channels(
            gh_read,
            channels,
            manifest_path=Path(args.manifest),
            guard_path=Path(args.guard_test),
            reviewer_app_id=reviewer_app_id,
        )

    pending: list[str] = []
    # Каналы, из-за которых реально был запланирован отложенный повтор.
    # plan["retry"]["pending"] -- именно они, а не все не терминальные
    # решения последнего раунда: после успешного dispatch ожидания нет.
    retry_pending: list[str] = []
    while True:
        # Snap -- только порядок готовых кандидатов (перестановка). Все жёсткие
        # гейты ниже применяются к его порядку независимо, поэтому Snap не
        # может ни добавить dispatch, ни обойти лимиты lane/dispatch и дедуп
        # PR/head.
        ready = [decision for decision in decisions if decision.dispatches]
        ordered_ready, plan["snap"] = snap_prioritize(
            ready, channels, lane_capacity
        )

        selected: list[Decision] = []
        selected_lane_counts: dict[str, int] = {}
        selected_prs: set[tuple[str, str]] = set()
        selected_heads: set[tuple[str, str]] = set()
        # Кандидаты на (полоса, PR): не более одного кандидата на PR. При
        # нескольких каналах одного PR выбирается тот, чей allowed_paths
        # совпадает с актуальным diff PR (fail-closed иначе -- см. план).
        groups: dict[tuple[str, str], list[Decision]] = {}
        for decision in ordered_ready:
            key = (decision.repository.casefold(), str(decision.pr))
            groups.setdefault(key, []).append(decision)
        chosen_for_pr: dict[tuple[str, str], Decision] = {}
        for key, candidates in groups.items():
            chosen, skip_reason = _pick_best_for_pr(candidates, channels, gh_read)
            if chosen is not None:
                chosen_for_pr[key] = chosen
            elif skip_reason is not None:
                plan.setdefault("skipped", []).append(
                    {
                        "pr": int(key[1]),
                        "channel_id": candidates[0].channel_id,
                        "reason": skip_reason,
                    }
                )
                if not plan.get("reason"):
                    plan["reason"] = skip_reason
        for decision in ordered_ready:
            if len(selected) >= dispatch_limit:
                break
            key = (decision.repository.casefold(), str(decision.pr))
            if decision is not chosen_for_pr.get(key):
                continue  # не выбран для этого PR (дубль, несовпадение путей или отказ)
            # Лимит полосы: active runs + уже выбранные в этом цикле. При лимите
            # 2 второй dispatch в ту же lane допустим, но только на ДРУГОЙ
            # PR/head: exact-SHA гейт и последовательность внутри PR
            # сохраняются.
            lane = decision.repository.casefold()
            if selected_lane_counts.get(lane, 0) >= lane_capacity.get(lane, 0):
                continue
            if key in selected_prs:
                continue
            if (lane, decision.head_sha) in selected_heads:
                continue
            if decision.action == "dispatch_producer" and (
                sum(
                    1
                    for chosen in selected
                    if chosen.action == "dispatch_producer"
                )
                >= retry.producer_dispatch_limit
            ):
                # HARNESS_PRODUCER_DISPATCH_LIMIT: за прогон не больше N
                # producer-dispatch'ей (default 1) -- защита от шторма.
                continue
            selected.append(decision)
            selected_lane_counts[lane] = selected_lane_counts.get(lane, 0) + 1
            selected_prs.add(key)
            selected_heads.add((lane, decision.head_sha))

        # Ограниченный self-retry: цикл ничего не диспатчил, но есть канал в
        # не терминальном состоянии -- он может измениться без события,
        # которое увидел бы train (новый push, завершение check'ов/review в
        # ЧУЖОМ репозитории). Ждём interval и переоцениваем только такие
        # каналы, пока не истечёт budget. Реальный event отменяет этот прогон
        # (concurrency cancel-in-progress), поэтому ожидание не блокирует
        # очередь.
        pending = [d.channel_id for d in decisions if not d.terminal]
        remaining = deadline - clock()
        if (
            selected
            or bootstrap.decision is not None
            or mode != "apply"
            or not pending
            or remaining <= 0
            or retry_rounds >= MAX_RETRY_ROUNDS
        ):
            break
        retry_rounds += 1
        retry_pending = pending
        # Backoff: пауза не меньше interval и не меньше максимального
        # backoff'а не терминальных решений (экспонента с капом) -- без
        # tight-loop на retryable-стадиях.
        hint = max(
            (d.backoff for d in decisions if not d.terminal), default=0.0
        )
        delay = min(max(retry_interval, hint), remaining)
        print(
            "merge_train: цикл без dispatch; повтор через "
            f"{delay:.0f}s (раунд {retry_rounds}); каналы: "
            f"{', '.join(pending)}",
            file=sys.stderr,
        )
        sleep(delay)
        for index, channel_id in enumerate(pending):
            if clock() >= cycle_deadline:
                # Бюджет цикла исчерпан: оставшиеся pending-каналы не
                # переоцениваются этим прогоном (прежние решения сохраняются,
                # их подхватит следующий тик). Гейты не ослабляются.
                retry_deferred = pending[index:]
                plan.setdefault("scan_deferred", []).extend(retry_deferred)
                print(
                    "merge_train: WARNING бюджет цикла исчерпан на self-retry — "
                    f"не переоценено каналов: {len(retry_deferred)}",
                    file=sys.stderr,
                )
                break
            decision, rate_limited = evaluate_with_backoff(channel_id)
            if rate_limited:
                retry_deferred = pending[index + 1:]
                if retry_deferred:
                    plan.setdefault("scan_deferred", []).extend(retry_deferred)
                    print(
                        "merge_train: WARNING rate limit на self-retry — "
                        f"не переоценено каналов: {len(retry_deferred)}",
                        file=sys.stderr,
                    )
                break
            if decision is None:
                # Ошибка чтения: прежнее (не терминальное) решение
                # сохраняется, канал повторится в следующем раунде.
                continue
            decisions_by_id[channel_id] = decision
        decisions = [
            decisions_by_id[cid]
            for cid in report_channel_ids
            if cid in decisions_by_id
        ]
    plan["retry"] = {
        "attempts": retry_rounds,
        "pending": retry_pending,
        "budget_seconds": retry_budget,
        "interval_seconds": retry_interval,
    }
    plan["unreadable"] = unreadable
    plan["decisions"] = [decision.as_dict() for decision in decisions]
    plan["ready"] = [
        decision.channel_id
        for decision in decisions
        if decision.dispatch and not decision.review_fix
    ]
    # Reject-канал: merger диспатчится только чтобы отправить review-fix,
    # merge запрещён. Держим отдельно от ready, чтобы reject не выглядел
    # «готовым к merge» и не терялся из отчёта.
    plan["review_fix_ready"] = [
        decision.channel_id for decision in decisions if decision.review_fix
    ]
    plan["producer_ready"] = [
        decision.channel_id
        for decision in decisions
        if decision.action == "dispatch_producer"
    ]
    plan["selected"] = [decision.channel_id for decision in selected]

    meta_review_entries = (
        (plan.get("auto_channels") or {}).get("meta_review_dispatches") or []
    )
    if mode != "apply" or (
        not selected
        and not meta_review_entries
        and bootstrap.decision is None
    ):
        emit()
        return 0

    results: list[dict[str, Any]] = []
    waited: dict[str, Any] | None = None
    for chosen in selected:
        policy = channels[chosen.channel_id]
        # R1: TOCTOU -- PR мог уехать на новый head, а self-канал -- принести
        # другую policy в ветку. Повторяем exact проверку перед каждым POST.
        recheck = pre_dispatch_recheck(gh_read, policy, chosen)
        if recheck:
            if not plan.get("reason"):
                plan["reason"] = recheck
            results.append(
                {
                    "channel_id": chosen.channel_id,
                    "kind": {
                        "dispatch_producer": "producer",
                        "rerun_native": "native_rerun",
                    }.get(chosen.action, "merger"),
                    "dispatched": False,
                    "cancelled": True,
                    "reason": recheck,
                }
            )
            continue
        if chosen.action == "rerun_native":
            dispatched = rerun_native_run(gh, chosen)
        elif chosen.action == "dispatch_producer":
            dispatched = dispatch_producer(gh, chosen)
        else:
            dispatched = dispatch_merger(
                gh,
                gh_read,
                args.repo,
                chosen,
                lane_limit=lane_concurrency,
            )
            previous_run_ids = set(dispatched.pop("previous_run_ids", []))
            if dispatched.get("dispatched") and wait_after_dispatch:
                waited = wait_for_merger_run(
                    gh_read,
                    args.repo,
                    previous_run_ids=previous_run_ids,
                    timeout=args.wait_timeout,
                    poll=args.poll_interval,
                    sleep=sleep,
                    clock=clock,
                )
        results.append({"channel_id": chosen.channel_id, **dispatched})
    # Bootstrap policy-PR: доставляем merger'у ветку policy_ref, но только
    # если в этом тике ещё нет merger-dispatch в ту же полосу (очередь
    # последовательная) и не включён wait-режим с уже сделанным dispatch'ем
    # (он допускает ровно один dispatch за прогон).
    if bootstrap.decision is not None and bootstrap.policy is not None:
        manage_lane_used = any(
            chosen.action == "dispatch_merger"
            and same_repo(channels[chosen.channel_id].repository, MANAGE_REPO)
            for chosen in selected
        )
        if manage_lane_used or (wait_after_dispatch and results):
            plan["bootstrap"]["dispatched"] = {
                "dispatched": False,
                "busy": True,
                "reason": "в этом тике уже есть merger-dispatch",
            }
        else:
            recheck = pre_dispatch_recheck(
                gh_read,
                bootstrap.policy,
                bootstrap.decision,
                confirmed_unconfirmed=bool(
                    bootstrap.plan.get("unconfirmed_confirmed")
                ),
            )
            if recheck:
                plan["bootstrap"]["dispatched"] = {
                    "dispatched": False,
                    "cancelled": True,
                    "reason": recheck,
                }
            else:
                dispatched = dispatch_merger(
                    gh,
                    gh_read,
                    args.repo,
                    bootstrap.decision,
                    lane_limit=lane_concurrency,
                )
                previous_run_ids = set(dispatched.pop("previous_run_ids", []))
                if dispatched.get("dispatched") and wait_after_dispatch:
                    waited = wait_for_merger_run(
                        gh_read,
                        args.repo,
                        previous_run_ids=previous_run_ids,
                        timeout=args.wait_timeout,
                        poll=args.poll_interval,
                        sleep=sleep,
                        clock=clock,
                    )
                plan["bootstrap"]["dispatched"] = dispatched
                results.append(
                    {
                        "channel_id": bootstrap.decision.channel_id,
                        "kind": "merger",
                        **dispatched,
                    }
                )
    # PR без канала и без meta-review: запуск review -- работа харнеса,
    # а не оператора. Сбой dispatch'а -- failed (exit != 0), как у merger'ов.
    for entry in meta_review_entries:
        meta_result = dispatch_auto_meta_review(gh, entry)
        results.append(
            {
                "channel_id": str(entry.get("channel_id") or ""),
                "kind": "meta_review",
                "repository": entry.get("repository"),
                "pr": entry.get("pr"),
                "head_sha": entry.get("head_sha"),
                **meta_result,
            }
        )
    plan["dispatched"] = results
    plan["waited"] = waited
    emit()
    # Частичный сбой не маскируется успехом соседнего dispatch'а: зелёный
    # exit только когда КАЖДЫЙ выбранный dispatch выполнен. Busy-гонки
    # (lane занята) и TOCTOU-отмены -- штатные skip, не ошибки.
    failed = [
        result
        for result in results
        if not result.get("dispatched")
        and not result.get("busy")
        and not result.get("cancelled")
    ]
    if failed:
        for result in failed:
            print(
                "merge_train: dispatch FAILED "
                f"{result.get('channel_id')}: "
                f"{result.get('reason') or 'reason unknown'}",
                file=sys.stderr,
            )
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", default=str(DEFAULT_MANIFEST))
    parser.add_argument(
        "--guard-test",
        default=str(ROOT / "tests" / "test_manual_dev_merge.py"),
        help="channel_gen: guard-тест policy-множеств (auto channels)",
    )
    parser.add_argument("--repo", default=MANAGE_REPO)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="только план (default для workflow_dispatch)",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="реальный dispatch (default для workflow_run event)",
    )
    parser.add_argument("--limit", type=int, default=0, help="максимум каналов для оценки (0 = все)")
    parser.add_argument("--run-history", type=int, default=DEFAULT_RUN_HISTORY)
    parser.add_argument("--reviewer-app-id", default="")
    parser.add_argument("--manage-app-id", default="")
    parser.add_argument("--merger-operator", default="")
    parser.add_argument("--dispatch-actor", default="")
    parser.add_argument("--pause-value", default=None)
    parser.add_argument("--event-name", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    parser.add_argument("--event-path", default=os.environ.get("GITHUB_EVENT_PATH", ""))
    parser.add_argument("--wait", dest="wait", action="store_true")
    parser.add_argument("--no-wait", dest="wait", action="store_false")
    parser.set_defaults(wait=False)
    parser.add_argument("--wait-timeout", type=float, default=DEFAULT_WAIT_TIMEOUT)
    parser.add_argument("--poll-interval", type=float, default=DEFAULT_POLL_INTERVAL)
    parser.add_argument("--out", default="", help="JSON plan/result path")
    return parser


def protection_client(protection_gh: Any | None = None) -> Any | None:
    """Read-only клиент branch protection: явный аргумент или PROTECTION_TOKEN.

    Токен не обязателен: без него protection читается GITHUB_TOKEN'ом, его
    403 ведёт к declared mapping / честному fail-closed skip. Отдельный
    клиент нужен только потому, что administration есть у установки App.
    """
    if protection_gh is not None:
        return protection_gh
    token = os.environ.get("PROTECTION_TOKEN", "").strip()
    if not token:
        return None
    return GitHub(token=token)


def main(
    argv: list[str] | None = None,
    *,
    gh: Any = None,
    gh_read: Any = None,
    protection_gh: Any = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """CLI entrypoint.

    ``gh`` -- write-клиент App'а (POST dispatch'ей), ``gh_read`` -- read-клиент
    workflow ``GITHUB_TOKEN`` (все GET'ы), ``protection_gh`` -- read-only
    App-клиент administration: read (branch protection; ``PROTECTION_TOKEN``).
    В workflow им соответствуют ``APP_TOKEN``, ``GH_TOKEN`` и
    ``PROTECTION_TOKEN``; здесь они никогда не подменяют друг друга:
    apply без App-токена -- fail-closed, а не dispatch read-токеном.
    """
    args = build_parser().parse_args(argv)
    try:
        enforce_dispatch_ref(args.event_name, os.environ.get("GITHUB_REF", ""))
        event = read_event(args.event_name, args.event_path)
        mode = resolve_mode(
            event_name=event.name,
            dry_run=args.dry_run,
            apply=args.apply,
            producer_complete=event.producer_complete,
        )
    except MergeTrainError as exc:
        print(f"merge_train: {exc}", file=sys.stderr)
        return 2
    if gh is None or gh_read is None:
        read_token = (
            os.environ.get("GH_TOKEN", "").strip()
            or os.environ.get("GITHUB_TOKEN", "").strip()
        )
        app_token = os.environ.get("APP_TOKEN", "").strip()
        if gh_read is None:
            if not read_token:
                print("merge_train: GH_TOKEN (read) не задан", file=sys.stderr)
                return 2
            gh_read = GitHub(token=read_token)
        if gh is None:
            if app_token:
                gh = GitHub(token=app_token)
            elif mode == "dry_run":
                # POST в dry-run не выполняется: read-клиента достаточно.
                gh = gh_read
            else:
                print(
                    "merge_train: APP_TOKEN (write) не задан для apply",
                    file=sys.stderr,
                )
                return 2
    if protection_gh is None:
        protection_gh = protection_client()
    try:
        return run_train(
            gh,
            gh_read,
            args,
            event,
            mode,
            sleep=sleep,
            clock=clock,
            protection_gh=protection_gh,
        )
    except (MergeTrainError, mdm.ManualDevMergeError, GitHubError) as exc:
        print(f"merge_train: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 -- unexpected error is fail-closed
        print(
            f"merge_train: ошибка: {type(exc).__name__}: {str(exc)[:400]}",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
