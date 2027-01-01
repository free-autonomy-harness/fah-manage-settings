#!/usr/bin/env python3
"""Доверенный merge для замороженных manual-development каналов.

Это отдельный узкий контур для dev-PR, которые нельзя закрыть обычным
``kernel-merge`` (у него allow-list только для fah-core).  Политика
канала хранится в ``manual-dev-channels.yml``; workflow_dispatch передаёт
только ``channel_id`` и ожидаемый ``expected_head_sha``.

Все гейты обязательны и fail-closed:

1. PR открыт, не draft, принадлежит ровно замороженному repository;
   base/head ref, номер PR и exact 40-символьный head SHA совпадают с
   каналом и входом оператора; fork/base-repo mismatch запрещены.  На
   первом снимке допускается ``mergeable_state=blocked``: обязательный
   meta-review ещё не запускался, поэтому GitHub блокирует merge до
   dispatch.  ``mergeable=false/null`` и ``dirty/unknown`` отклоняются
   всегда;
2. состав файлов читается полностью, проверяется на immune-пути
   ``manage-settings/``/``verify/`` и, если канал задаёт exact-set, должен
   совпасть с ним буквально.  Если GitHub не отдаёт textual patch для
   added/modified файла (большой текстовый файл), patch заменяется только
   contents blob на exact head SHA: строгий UTF-8, без NUL, в разумном
   размере; бинарный/недоступный blob отклоняется как отсутствующий patch.
   Проверки rename/copy/mode/binary/submodule при этом не ослабляются;
3. pause state ``HARNESS_PAUSED`` известен (``true``/``false``) в trusted
   manage-repo и в target-repo; отсутствие/ошибка/мусор = fail-closed;
4. каждый native check канала завершён успешно на exact SHA и создан App,
   отличным от reviewer и merger;
5. merger сам отправляет repository_dispatch ``meta-review`` в fah-verify с
   mode=manual-channel, channel_id и issue-контекстом.  Вердиком считается
   только НОВЫЙ check run reviewer App на exact SHA, success, с details_url,
   указывающим на workflow run в fah-verify; старый success не переносится,
   кроме явного reuse: самый свежий success на exact SHA, в summary которого
   опубликован ``Base: <sha>``, ровно равный текущему base SHA (контракт
   T133 PR-M2); при другом/отсутствующем Base старый success не evidence и
   поток ревью расходуется как раньше.  Failure с ``verdict=unavailable`` в
   output title/summary отличается от
   reject: unavailable допускает ровно один повторный dispatch в этом же
   merge-запуске, reject не повторяется.  Существующий reject на exact SHA
   (cached reject по check run в GitHub) блокирует повторный запуск без
   нового dispatch и указывает check id/url в reason;
6. для канала без issue PR title и body обязаны быть non-empty, иначе
   reviewer не получает self-contained контекст и merge запрещён;
7. непосредственно перед merge PR, paths, pause, native checks и новый
   review перечитываются; base SHA также должен остаться тем же.  На этом
   TOCTOU-снимке ``blocked`` уже не принимается: mergeable_state обязан быть
   ``clean`` или ``unstable``.  Merge API получает exact ``sha`` head SHA.
   Для ``policy_ref != main`` git/ref перечитывается ещё раз прямо перед
   merge и обязан по-прежнему указывать на head PR.

На meta-review reject/failure merger не только отказывает merge, но и
формирует masked task-спеку ``review-fix-spec`` для следующего агентского
прогона на ветке PR: exact head, masked title/summary/пункты, запрет
повторять тот же SHA, cap два сигнала на PR (прежние reject-вердикты
reviewer App по коммитам PR считаются read-only).  Issue для этого не
резолвится, не комментируется и не получает лейблов; спеку несёт результат
прогона (artifact ``manual-dev-merge-result.json`` и stdout-лог).  Прямой
запуск агента на ветке без issue сейчас не поддерживается (``fah-work``
``agent.yml`` требует issue), поэтому merger ничего не запускает и ничего
не мутирует, а ошибка остаётся fail-closed с причиной в тексте.

Сбой merge-контура вне content reject (pause/403, dispatch error, workflow
error, таймаут без вердикта, неизвестный канал) issue тоже не создаёт и не
мутирует: в результат прогона кладётся структурированный
``merge-failure-signal`` (``error_class`` infra/retryable/owner, masked
reason, пройденные этапы).  Классификация -- Snap ``decide()``, при его
недоступности детерминированный fallback по маркерам.  Создание
unconfirmed issue по этому сигналу -- задача core-стороны.

Процесс не поддерживает FORCE, rebase, issue labels/close/delete и произвольный
repository.  Неизвестный или disabled канал всегда отклоняется.

``policy_ref`` (workflow input) отделяет КОД от ДАННЫХ: workflow и скрипт
всегда исполняются из ``main``, а ``manual-dev-channels.yml`` может быть
прочитан с указанной ветки через git/contents API.  Ветка сначала резолвится
в exact commit SHA, и файл читается строго по этому SHA (а SHA пишется в
результат для аудита); имя ref не может быть вложенным ``refs/`` после
``refs/heads/``.  Этот SHA обязан совпадать с head PR, который мержится:
policy читается с коммита, а merge идёт по head, поэтому force-push ветки
между чтением policy и проверкой PR иначе позволил бы смержить PR под policy
другого коммита (TOCTOU).  Для self-канала ``policy_ref`` -- это ``head_ref``
PR, так что SHA ветки обязан быть ровно head.  Чтение разрешено только для
self-канала (manage-репо, allowed_paths содержит policy-файл), запись канала
с ветки обязана совпадать с main либо быть НОВЫМ channel_id.  Новый канал
допускается только в ровно одной форме: repository ``fah-manage-settings``,
base_ref ``main``, ``head_ref == policy_ref``, enabled, native_checks ровно
``test``, allowed_paths ровно ``manual-dev-channels.yml`` +
``tests/test_manual_dev_merge.py``, а ``pr`` -- номер единственного
открытого PR этого репо на exact head SHA ветки (pulls API; чужой/форк/
несуществующий PR отклоняется).  Любое расхождение существующей записи
(allowed_paths/native/head_ref/pr/enabled) или недопустимая форма нового
канала отклоняются до мутаций.  Дополнительные новые каналы в ``policy_ref``
допустимы только как часть диффа самого мерджащегося PR: ``policy_ref``
указывает ровно на его head и PR меняет policy-файл (Files API) -- тогда
после merge весь документ станет обычной main-политикой; иначе лишний новый
канал отклоняется.  Для обычных каналов ``policy_ref`` обязан быть ``main``.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import errno
import json
import os
import re
import stat
import sys
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

# Единственный redaction-хелпер manage-репо: masked-спека meta-review проходит
# через него, поэтому значение секрета не попадает ни в artifact, ни в лог.
from decision_model import _redact as redact_secret_value  # noqa: E402
from fah_config import canonical_owner, canonical_repo, same_repo  # noqa: E402
from gh import GitHub, GitHubError  # noqa: E402
from review_stream_dispatch import (  # noqa: E402
    select_review_stream,
    stream_payload_fields,
)

OWNER = canonical_owner()
VERIFY_REPO = canonical_repo("verify")
MANAGE_REPO = canonical_repo("manage")
CORE_REPO = canonical_repo("core")
REVIEW_CHECK_NAME = "meta-review"
PAUSE_VARIABLE = "HARNESS_PAUSED"
POLICY_FILE = "manual-dev-channels.yml"
# repository_dispatch типы, которые слушает fah-core dispatch.yml
# (core dispatch.yml: types: [review-fix, merge-failure]). Merger -- только
# отправитель: валидация, дедуп по head SHA, cap и ledger живут в core
# (scripts/dispatch.py: handle_review_fix / handle_merge_failure).
REVIEW_FIX_DISPATCH_EVENT = "review-fix"
MERGE_FAILURE_DISPATCH_EVENT = "merge-failure"
# Недоставленный сигнал не должен теряться: result-artifact несёт явный
# retryable-маркер, по которому merge_train повторяет merger в пределах cap'а
# (иначе запись «merger уже диспатчился» запирает review-fix навсегда).
FORWARD_ERROR_FIELD = "forward_error"
FORWARD_ERROR_CLASS = "retryable"
# Review-fix ledger-гейты merger'а (defence in depth, гонка 26.12). Имена env
# и дефолты зеркалят merge_train (там живёт ledger-reader; отсюда импорт
# merge_train невозможен -- цикл). Источник значений -- fah.config.yml
# (секция review_fix): только имена env и дефолты, без секретов.
REVIEW_FIX_MARKER_ENV = "HARNESS_REVIEW_FIX_MARKER"
REVIEW_FIX_ACTIVE_TTL_ENV = "HARNESS_REVIEW_FIX_ACTIVE_TTL_MINUTES"
REVIEW_FIX_REBUILD_FRESH_ENV = "HARNESS_REVIEW_FIX_REBUILD_FRESH_MINUTES"
REVIEW_FIX_CONFIG_FILE = ROOT / "fah.config.yml"
# Декларативная секция immune_review (mirror fah-verify: fah.config.yml +
# config_sync). enabled=true (default) — hard ban по immune-путям снят,
# вердикт даёт обязательная Harness²-панель (approve в check-run summary
# meta-review на exact head); enabled=false — прежний hard ban.
IMMUNE_REVIEW_CONFIG_FILE = ROOT / "fah.config.yml"
DEFAULT_REVIEW_FIX_MARKER = "<!-- harness-review-fix v1 -->"
DEFAULT_REVIEW_FIX_ACTIVE_TTL_MINUTES = 45.0
DEFAULT_REVIEW_FIX_REBUILD_FRESH_MINUTES = 10.0
MAX_REVIEW_FIX_FRESH_WINDOW_MINUTES = 24 * 60.0
# Лимиты и формы, которые строго валидирует fah-core при приёме события
# (core scripts/dispatch.py: REVIEW_FIX_TITLE_LIMIT=500,
# REVIEW_FIX_POINT_LIMIT=1000, REVIEW_FIX_SUMMARY_LIMIT=2000,
# REVIEW_FIX_INSTRUCTION_LIMIT=8000, REVIEW_FIX_SECRET_NAME_RE,
# REVIEW_FIX_BEARER_RE, MERGE_FAILURE_KEYS). Держим их здесь зеркалом
# контракта: спека merger'а режет текст по своим лимитам (2000), а ядро --
# по своим, и payload с 501-2000-символьным title отклоняется целиком.
CORE_REVIEW_FIX_TITLE_LIMIT = 500
CORE_REVIEW_FIX_SUMMARY_LIMIT = 2000
CORE_REVIEW_FIX_POINT_LIMIT = 1000
CORE_REVIEW_FIX_INSTRUCTION_LIMIT = 8000
CORE_REVIEW_FIX_SECRET_NAME_RE = re.compile(
    r"(?i)(?<![a-z0-9])(?:[a-z0-9]+[_-])+(?:key|token|secret|password|passwd)"
    r"(?![a-z0-9])"
    r"|\b(?:key|token|secret|password|passwd)\s*[:=]\s*\S{6,}"
)
CORE_REVIEW_FIX_BEARER_RE = re.compile(r"(?i)\bbearer\s+\S+")
CORE_REVIEW_FIX_REPO_RE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*"
)
CORE_REVIEW_FIX_SHA_RE = re.compile(r"[0-9a-f]{40}")
# Ядро отклоняет текст с управляющими символами, кроме \n и \t
# (dispatch.py: `ord(ch) < 32 and ch not in "\n\t"`).  \r в summary ревью
# отклонил бы событие целиком и сигнал бы потерялся -- такие символы
# заменяются пробелом до отправки.
CORE_REVIEW_FIX_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f]")
CORE_REVIEW_FIX_URL_LIMIT = 2000
# Canonical-форма review-fix, которую принимает fah-core
# (core scripts/dispatch.py: REVIEW_FIX_PAYLOAD_KEYS / REVIEW_FIX_SPEC_KEYS).
# Это единственная форма, влезающая в лимит GitHub: repository_dispatch
# допускает не больше 10 top-level свойств client_payload, а merger-shape
# ядра (REVIEW_FIX_MERGER_KEYS) требует 17 обязательных ключей + base_sha.
CORE_REVIEW_FIX_PAYLOAD_KEYS = frozenset(
    {"repo", "pr", "head_sha", "head_ref", "base_sha", "spec"}
)
CORE_REVIEW_FIX_SPEC_KEYS = frozenset(
    {
        "title",
        "summary",
        "points",
        "instruction",
        "capped",
        "review_run_id",
        "details_url",
    }
)
# GitHub repository_dispatch: client_payload -- не больше 10 top-level свойств.
GITHUB_DISPATCH_MAX_PAYLOAD_PROPERTIES = 10
# Замена не должна сама матчиться core-регексами (проверено на них).
CORE_REDACTED = "REDACTED"
# Новый self-канал (channel_id отсутствует в main) допускается только в
# ровно этой форме: иначе запись на ветке -- данные, полностью контролируемые
# автором PR, -- могла бы авторизовать merge в другую базу, с широкими путями
# или чужими native checks.
NEW_SELF_CHANNEL_BASE_REF = "main"
NEW_SELF_CHANNEL_NATIVE_CHECKS = ("test",)
NEW_SELF_CHANNEL_ALLOWED_PATHS = (
    POLICY_FILE,
    "tests/test_manual_dev_merge.py",
)
DEFAULT_POLICY_REF = "main"
DEFAULT_MANIFEST = ROOT / "manual-dev-channels.yml"
# Ожидание одного прогона meta-review: не больше 15 минут.  Workflow может
# передать большее значение (var MANUAL_DEV_MERGE_REVIEW_WAIT_SECONDS), но
# merger ужимает его до MAX и фиксирует это в результате: два повтора по 25
# минут не оставляли резерва публикации в 120-минутном job timeout.
DEFAULT_REVIEW_WAIT_SECONDS = 900.0
MAX_REVIEW_WAIT_SECONDS = 900.0
DEFAULT_POLL_SECONDS = 10.0
MAX_CHECK_RUN_PAGES = 50
MAX_FILE_PAGES = 40
# Транзиентные ответы GitHub и неготовый mergeability: ровно один повтор на
# класс с backoff из env.  Без этого 429 уходил в терминальный failure, а
# mergeable_state=unknown -- в «PR не mergeable» без повтора.
API_RETRY_LIMIT = 1
MERGEABLE_UNKNOWN_RETRIES = 1
# mergeable_state=dirty сразу после force-push/rebuild ветки (train lifecycle)
# -- транзиент: GitHub пересчитывает mergeability асинхронно, и несколько
# секунд отдаёт dirty, хотя конфликта нет.  Выровнено с
# MERGEABLE_UNKNOWN_RETRIES по механизму (backoff из RETRY_BACKOFF_ENV,
# запись в result["mergeable_retries"], терминальный отказ после исчерпания);
# лимит ограничен, чтобы настоящий конфликт не крутил job.
MERGEABLE_DIRTY_RETRIES = 2
RETRY_BACKOFF_ENV = "HARNESS_MERGER_RETRY_BACKOFF_SECONDS"
DEFAULT_RETRY_BACKOFF_SECONDS = 30.0
MAX_RETRY_BACKOFF_SECONDS = 300.0
# Contents API на exact SHA используется только когда GitHub не отдал
# textual patch (большой текстовый файл).  Лимит совпадает с практическим
# пределом contents payload и не даёт раздуть проверку произвольным blob.
MAX_TEXT_BLOB_BYTES = 1_048_576
# Локальный манифест каналов (manual-dev-channels.yml) читается из checkout:
# реальный файл — сотни КБ, 4 МиБ с большим запасом. Лимит выровнен с
# fah-core scripts.common.MAX_JSON_BYTES и chronicle.MAX_TREE_FILE_BYTES.
MAX_POLICY_FILE_BYTES = 4 * 1024 * 1024
# fah.config.yml из checkout (оператор-локальный доверенный конфиг): реальный
# файл ~8 КБ; лимит выровнен с scripts/harness_config.MAX_FILE_BYTES (256 КиБ).
MAX_CONFIG_FILE_BYTES = 256 * 1024
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

# Review-fix: на meta-review reject merger формирует masked task-спеку для
# следующего агентского прогона на ветке PR.  Issue не резолвится, не
# комментируется и не получает лейблов: сигнал живёт в результате прогона
# (artifact manual-dev-merge-result.json + stdout-лог).  Cap -- два сигнала на
# PR: считаются прежние reject-вердикты reviewer App по коммитам PR (read-only,
# никакого отдельного состояния не вводится).
REVIEW_FIX_SPEC_VERSION = 1
REVIEW_FIX_MAX_SIGNALS = 2
REVIEW_FIX_SUMMARY_LIMIT = 2000
REVIEW_FIX_MAX_POINTS = 20
REVIEW_FIX_MAX_COMMIT_PAGES = 10
REVIEW_FIX_INSTRUCTION = (
    "Тот же SHA не повторять: следующий прогон должен учесть пункты "
    "meta-review и дать новый head."
)
# Merge-failure signal: при сбое merge-контура (НЕ content reject) merger
# кладёт в результат структурированный сигнал для core-стороны: та решает,
# создавать ли unconfirmed issue.  Здесь нет ни одного issues API вызова --
# merger только эмитит данные (artifact + stdout), ничего не мутируя.
MERGE_FAILURE_SIGNAL_KIND = "merge-failure-signal"
MERGE_FAILURE_SIGNAL_VERSION = 1
MERGE_FAILURE_CLASSES = ("infra", "retryable", "owner")
MERGE_FAILURE_REASON_LIMIT = 2000
# Snap -- только суждение: низкая confidence или значение вне объявленных
# классов отбрасываются детерминированным fallback'ом.
MERGE_FAILURE_SNAP_MIN_CONFIDENCE = 0.4
MERGE_FAILURE_SNAP_TIMEOUT = 15.0
SNAP_DECISIONS_KILL_SWITCH = "HARNESS_SNAP_DECISIONS"

# Детерминированный fallback-классификатор: подстроки masked reason'а.
# Owner-маркеры проверяются первыми и специфичнее retryable: сообщение о
# включённом pause может нести слово "unavailable" про target-переменную.
_OWNER_MARKERS = (
    "pause включ",  # HARNESS_PAUSED=true: снимает владелец
    "harness_paused=true",
    "disabled",  # канал выключен
    "unknown channel",  # нет записи в frozen policy
    "не совпадает с repository",  # lane другой полосы
    "gh_token не задан",
    "--reviewer-app-id",
    "--manage-app-id",
    "app ids",
    "policy_ref",
    "небезопасн",  # path/ref/channel_id
    "duplicate",
    "owner",
)
_RETRYABLE_MARKERS = (
    "таймаут",
    "timeout",
    "timed out",
    "unavailable",
    "rate limit",
    "network",
    "connection",
    "ещё не завершён",
    "не завершён",
    # Транзиентные классы P1: mergeability ещё считается / head сдвинулся.
    "mergeable_state=unknown",
    "mergeability",
    "stale/incorrect head sha",
    "head изменился",
    # Отложенный immune-гейт: панель Harness² ещё не дала approve на exact head.
    "merge отложен (retryable)",
    "immune-панель",
)
# Токен-паттерны маскируются независимо от env: check-run summary может нести
# секрет, которого нет в окружении этого процесса.  Private-key block и JWT --
# те же формы, которые core (common.py SECRET_VALUE_RES) и work
# (FORBIDDEN_PATTERNS) отвергают целиком: без маскирования событие теряется.
_MASK_PATTERNS = (
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
            r".*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
            re.DOTALL,
        ),
        "***",
    ),
    (
        re.compile(
            r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
        ),
        "***",
    ),
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), "***"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"), "***"),
    (re.compile(r"sk-[A-Za-z0-9_-]{16,}"), "***"),
    (re.compile(r"nvapi-[A-Za-z0-9_-]{16,}"), "***"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "***"),
    (re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"), "***"),
    (re.compile(r"(https?://)[^/\s:@]+:[^/\s@]+@"), r"\1***@"),
)
# Имена env-переменных с секретами: значение маскируется целиком.
_SECRET_ENV_RE = re.compile(
    r"(?i)(?:^|_)(?:token|secret|password|passwd|credential|api_?key|private_?key)(?:$|_)"
)

CHANNEL_ID_RE = re.compile(r"^[a-z0-9](?:[a-z0-9._-]{0,62}[a-z0-9])?$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
# Lane merger'а уходит в concurrency group workflow, поэтому разрешены только
# безопасные символы; значение обязано быть ровно каноническим repository
# канала (alias-формы не должны создавать отдельную полосу).
LANE_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
# policy_ref -- только имя ветки (после нормализации refs/heads/...):
# тот же безопасный charset, что у веток канала.
POLICY_REF_RE = REF_RE
CHECK_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")

IMMUNE_PATH_EXACT = frozenset({"manage-settings", "verify"})
IMMUNE_PATH_PREFIXES = ("manage-settings/", "verify/")
BAD_PATCH_MARKERS = (
    "new file mode",
    "deleted file mode",
    "old mode ",
    "new mode ",
    "rename from ",
    "rename to ",
    "copy from ",
    "copy to ",
    "Subproject commit",
    "GIT binary patch",
)
ALLOWED_FILE_STATUSES = frozenset({"added", "modified", "removed"})

# Initial snapshot may be `blocked`: the mandatory meta-review has not been
# dispatched yet, so GitHub refuses merge until this merger reviews the PR.
# The TOCTOU snapshot before PUT merge stays strict.
INITIAL_MERGEABLE_STATES = frozenset({"clean", "unstable", "blocked"})
FINAL_MERGEABLE_STATES = frozenset({"clean", "unstable"})

TOP_LEVEL_KEYS = frozenset({"version", "owner", "channels"})
CHANNEL_KEYS = frozenset(
    {
        "enabled",
        "repository",
        "base_ref",
        "head_ref",
        "pr",
        "native_checks",
        "issue",
        "issue_repo",
        "allowed_paths",
    }
)


class ManualDevMergeError(RuntimeError):
    """Fail-closed отказ: merge не должен выполняться."""

    # Review-fix спека, подготовленная к reject-пути: main переносит её в
    # итоговый JSON-результат (artifact), даже когда merge-функция бросила
    # исключение и её локальный result потерян.
    review_fix_spec: dict[str, Any] | None = None
    # True только для reject по содержанию meta-review: такому сбою уже
    # соответствует review-fix spec, отдельный merge-failure signal не нужен.
    content_reject: bool = False


class PauseUnknownError(ManualDevMergeError):
    """Target pause variable unreadable (HTTP status) -- неизвестно, не false.

    Отдельный подкласс нужен train'у: только 403/404 на чтении target-переменной
    можно считать advisory (merger всё равно перепроверит pause fail-closed),
    а сетевые/5xx ошибки должны оставаться фатальными.
    """

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


# Лейбл PR, пока merge-failure unconfirmed issue не разобран (план 1.2):
# merge-кандидат снимается с очереди до снятия лейбла, но PR не закрывается
# и не reject'ится навсегда. Имя совпадает с дефолтом fah-core
# (unconfirmed.labels.pr_unconfirmed); переопределяется env
# HARNESS_UNCONFIRMED_PR_LABEL или секцией unconfirmed fah.config.yml.
PR_UNCONFIRMED_LABEL_ENV = "HARNESS_UNCONFIRMED_PR_LABEL"
DEFAULT_PR_UNCONFIRMED_LABEL = "harness:unconfirmed"
PR_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}$")
CONFIG_PATH = ROOT / "fah.config.yml"


class UnconfirmedLabelError(ManualDevMergeError):
    """PR помечен unconfirmed-лейблом: merge отложен до снятия, не reject.

    ``deferred=True``: это не merge-failure и не content reject -- сигнал в
    fah-core не отправляется, train не считает прогон потраченной попыткой
    (после снятия лейбла канал снова оценивается штатно).
    """

    deferred: bool = True


def _unconfirmed_section(config_path: str | Path | None = None) -> dict[str, Any]:
    path = CONFIG_PATH if config_path is None else Path(config_path)
    try:
        doc = yaml.safe_load(_read_config_text(path))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
        print(
            f"manual_dev_merge: WARNING {path}: {exc} -- unconfirmed label "
            "использует встроенный default",
            file=sys.stderr,
        )
        return {}
    section = doc.get("unconfirmed") if isinstance(doc, dict) else None
    return dict(section) if isinstance(section, dict) else {}


def pr_unconfirmed_label(
    env: Mapping[str, str] | None = None,
    *,
    config_path: str | Path | None = None,
    prefix: str = "manual_dev_merge",
) -> str:
    """Имя unconfirmed-лейбла PR: env -> секция unconfirmed -> дефолт.

    Стиль merge.retry/review_fix: в fah.config.yml только имя env-переменной
    и дефолт; пусто/мусор -> встроенный default с warning (fail-safe).
    """
    source: Mapping[str, str] = os.environ if env is None else env
    section = _unconfirmed_section(config_path)
    raw = source.get(PR_UNCONFIRMED_LABEL_ENV)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raw = section.get(PR_UNCONFIRMED_LABEL_ENV)
    if raw is None:
        return DEFAULT_PR_UNCONFIRMED_LABEL
    if not isinstance(raw, str):
        print(
            f"{prefix}: WARNING {PR_UNCONFIRMED_LABEL_ENV}={raw!r} "
            f"некорректен (нужна строка-имя label) -- используется default "
            f"{DEFAULT_PR_UNCONFIRMED_LABEL!r}",
            file=sys.stderr,
        )
        return DEFAULT_PR_UNCONFIRMED_LABEL
    text = raw.strip()
    if not text:
        return DEFAULT_PR_UNCONFIRMED_LABEL
    if not PR_LABEL_RE.fullmatch(text):
        print(
            f"{prefix}: WARNING {PR_UNCONFIRMED_LABEL_ENV}={raw!r} "
            f"некорректен (нужно имя label {PR_LABEL_RE.pattern}) -- "
            f"используется default {DEFAULT_PR_UNCONFIRMED_LABEL!r}",
            file=sys.stderr,
        )
        return DEFAULT_PR_UNCONFIRMED_LABEL
    return text


def pr_label_names(pr: Any) -> set[str] | None:
    """Имена labels PR; None -- поле есть, но не распознано (fail-closed)."""
    if not isinstance(pr, dict):
        return None
    raw = pr.get("labels")
    if raw is None:
        return set()
    if not isinstance(raw, list):
        return None
    names: set[str] = set()
    for item in raw:
        if isinstance(item, dict):
            name = item.get("name")
            if not isinstance(name, str) or not name.strip():
                return None
            names.add(name.strip())
        elif isinstance(item, str) and item.strip():
            names.add(item.strip())
        else:
            return None
    return names


def pr_has_unconfirmed_label(pr: Any, label: str) -> bool | None:
    """True/False по labels PR; None -- labels не прочитаны (fail-closed)."""
    names = pr_label_names(pr)
    if names is None:
        return None
    wanted = str(label or "").strip().casefold()
    if not wanted:
        return False
    return any(name.casefold() == wanted for name in names)


def require_pr_not_unconfirmed(pr: Any, *, label: str) -> None:
    """Defense-in-depth гейт merger'а: лейбл есть -> merge отложен (не reject)."""
    has = pr_has_unconfirmed_label(pr, label)
    if has is None:
        raise ManualDevMergeError(
            "PR labels не распознаны -- merge запрещён (fail-closed)"
        )
    if has:
        raise UnconfirmedLabelError(
            f"PR помечен {label}: merge отложен до снятия (unconfirmed issue)"
        )


class StaleHeadError(ManualDevMergeError):
    """PR head больше не равен ожидаемому exact SHA.

    Это не content reject и не повод кешировать reject: вердикт/проверки
    относились к прежнему head, а работа продолжается на НОВОМ head.  Класс
    ошибки виден в результате (``review_class=stale``) и сигнале (retryable).
    """

    def __init__(self, expected: str, actual: str) -> None:
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"stale/incorrect head SHA: expected {expected}, got {actual or 'missing'}"
        )


@dataclass(frozen=True)
class ChannelPolicy:
    channel_id: str
    enabled: bool
    repository: str
    base_ref: str
    head_ref: str
    pr: int
    native_checks: tuple[str, ...]
    issue: int | None
    issue_repo: str | None
    allowed_paths: tuple[str, ...] | None


# --------------------------------------------------------------------- policy
def _normalize_literal_path(raw: str, *, context: str) -> str:
    """Literal path без нормализации: path-alias не должен проходить scope."""
    path = str(raw or "")
    if path != path.strip() or not path:
        raise ManualDevMergeError(f"{context}: небезопасный путь {raw!r}")
    if "\\" in path or path.startswith("/") or path.startswith("./"):
        raise ManualDevMergeError(f"{context}: небезопасный путь {raw!r}")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ManualDevMergeError(f"{context}: небезопасный путь {raw!r}")
    return path


def _validate_ref(raw: Any, *, field: str) -> str:
    if not isinstance(raw, str):
        raise ManualDevMergeError(f"{field}: ожидается строка, got {raw!r}")
    value = raw
    if not REF_RE.fullmatch(value):
        raise ManualDevMergeError(f"{field}: небезопасное имя ветки {raw!r}")
    if value.endswith("/") or "//" in value or ".." in value or "@{" in value:
        raise ManualDevMergeError(f"{field}: небезопасное имя ветки {raw!r}")
    return value


def _validate_repo(raw: Any, *, field: str) -> str:
    if not isinstance(raw, str):
        raise ManualDevMergeError(f"{field}: ожидается owner/repo строка, got {raw!r}")
    value = raw
    if not REPO_RE.fullmatch(value):
        raise ManualDevMergeError(f"{field}: ожидается owner/repo, got {raw!r}")
    if value.split("/", 1)[0].casefold() != OWNER.casefold():
        raise ManualDevMergeError(
            f"{field}: repository должен принадлежать {OWNER}, got {value!r}"
        )
    return value


def validate_lane(raw: Any, policy: ChannelPolicy) -> str:
    """Fail-closed проверка lane: ровно канонический ``<owner>/<repo>``.

    Один repository = одна последовательная полоса merger'а, а concurrency
    group workflow строится из сырого ``inputs.lane``.  Поэтому lane не
    нормализуется ни по регистру, ни по слэшам: ``Owner/Repo`` -- это уже
    другая строка и, значит, другая полоса.  Принимается только точное
    совпадение с ``policy.repository``; alias-формы (``owner//repo/``,
    ``owner/repo/``, ``/owner/repo``) и любой отличающийся регистр
    отклоняются.  Возвращается канонический ``policy.repository``.
    """
    if not isinstance(raw, str):
        raise ManualDevMergeError(f"lane: ожидается строка owner/repo, got {raw!r}")
    lane = raw
    if not lane:
        raise ManualDevMergeError(
            "lane обязателен: передай канонический owner/repo канала "
            "(пустой lane дал бы отдельную полосу 'default')"
        )
    if lane != lane.strip() or not LANE_RE.fullmatch(lane):
        raise ManualDevMergeError(
            f"lane {raw!r}: допустим только канонический owner/repo "
            "без пробелов и посторонних символов"
        )
    parts = lane.split("/")
    if len(parts) != 2 or not all(parts):
        raise ManualDevMergeError(
            f"lane {lane!r}: нужен ровно один слэш и непустые owner/repo "
            "(alias-формы не создают отдельную полосу)"
        )
    if lane != policy.repository:
        raise ManualDevMergeError(
            f"lane {lane!r} не совпадает с repository канала "
            f"{policy.repository!r}: нужно точное совпадение owner/repo "
            "без нормализации регистра (одна полоса = один repository)"
        )
    return policy.repository


def _validate_channel(channel_id: str, raw: Any) -> ChannelPolicy:
    if not CHANNEL_ID_RE.fullmatch(channel_id):
        raise ManualDevMergeError(f"небезопасный channel_id {channel_id!r}")
    if not isinstance(raw, dict):
        raise ManualDevMergeError(f"channel {channel_id!r}: policy должен быть mapping")
    unknown = sorted(set(raw) - CHANNEL_KEYS)
    if unknown:
        raise ManualDevMergeError(
            f"channel {channel_id!r}: неизвестные поля: {', '.join(unknown)}"
        )
    missing = sorted(CHANNEL_KEYS - set(raw))
    if missing:
        raise ManualDevMergeError(
            f"channel {channel_id!r}: отсутствуют поля: {', '.join(missing)}"
        )

    enabled = raw["enabled"]
    if not isinstance(enabled, bool):
        raise ManualDevMergeError(f"channel {channel_id!r}: enabled должен быть boolean")

    repository = _validate_repo(raw["repository"], field=f"channel {channel_id}: repository")
    base_ref = _validate_ref(raw["base_ref"], field=f"channel {channel_id}: base_ref")
    head_ref = _validate_ref(raw["head_ref"], field=f"channel {channel_id}: head_ref")

    pr_raw = raw["pr"]
    if isinstance(pr_raw, bool) or not isinstance(pr_raw, int) or pr_raw <= 0:
        raise ManualDevMergeError(f"channel {channel_id!r}: pr должен быть положительным int")
    pr = int(pr_raw)

    native_raw = raw["native_checks"]
    if not isinstance(native_raw, list) or not native_raw:
        raise ManualDevMergeError(
            f"channel {channel_id!r}: native_checks должен быть непустым списком"
        )
    native_checks: list[str] = []
    for item in native_raw:
        if not isinstance(item, str):
            raise ManualDevMergeError(
                f"channel {channel_id!r}: native check должен быть строкой, got {item!r}"
            )
        name = item
        if not CHECK_NAME_RE.fullmatch(name):
            raise ManualDevMergeError(
                f"channel {channel_id!r}: небезопасное имя native check {item!r}"
            )
        if name in native_checks:
            raise ManualDevMergeError(
                f"channel {channel_id!r}: duplicate native check {name!r}"
            )
        native_checks.append(name)

    issue_raw = raw["issue"]
    issue_repo_raw = raw["issue_repo"]
    if issue_raw is None:
        issue = None
    elif isinstance(issue_raw, bool) or not isinstance(issue_raw, int) or issue_raw <= 0:
        raise ManualDevMergeError(
            f"channel {channel_id!r}: issue должен быть положительным int или null"
        )
    else:
        issue = int(issue_raw)
    if issue_repo_raw is None:
        issue_repo = None
    else:
        issue_repo = _validate_repo(
            issue_repo_raw, field=f"channel {channel_id}: issue_repo"
        )
    if bool(issue) != bool(issue_repo):
        raise ManualDevMergeError(
            f"channel {channel_id!r}: issue и issue_repo должны быть оба или оба null"
        )

    paths_raw = raw["allowed_paths"]
    if paths_raw is None:
        allowed_paths = None
    else:
        if not isinstance(paths_raw, list) or not paths_raw:
            raise ManualDevMergeError(
                f"channel {channel_id!r}: allowed_paths должен быть списком или null"
            )
        path_list: list[str] = []
        for item in paths_raw:
            if not isinstance(item, str):
                raise ManualDevMergeError(
                    f"channel {channel_id}: allowed path должен быть строкой, got {item!r}"
                )
            path = _normalize_literal_path(
                item, context=f"channel {channel_id}: allowed_paths"
            )
            if path in path_list:
                raise ManualDevMergeError(
                    f"channel {channel_id!r}: duplicate allowed path {path!r}"
                )
            path_list.append(path)
        allowed_paths = tuple(path_list)

    return ChannelPolicy(
        channel_id=channel_id,
        enabled=enabled,
        repository=repository,
        base_ref=base_ref,
        head_ref=head_ref,
        pr=pr,
        native_checks=tuple(native_checks),
        issue=issue,
        issue_repo=issue_repo,
        allowed_paths=allowed_paths,
    )


def _read_policy_text(path: Path) -> str:
    """Прочитать policy-файл checkout'а без симлинков и с лимитом байт.

    lstat + O_NOFOLLOW + fstat(S_ISREG), как fah-core chronicle
    ``_read_regular_nofollow``: симлинк/не обычный файл/превышение лимита —
    OSError до чтения целиком (fail-closed), вызывающий отдаёт
    ManualDevMergeError. Повторная проверка длины ловит гонку роста.
    """
    lst = os.lstat(path)
    if stat.S_ISLNK(lst.st_mode):
        raise OSError(errno.ELOOP, f"symlink rejected (fail-closed): {path}")
    try:
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise OSError(
                errno.ELOOP, f"symlink rejected (fail-closed): {path}"
            ) from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(
                errno.EINVAL, f"not a regular file (fail-closed): {path}"
            )
        if st.st_size > MAX_POLICY_FILE_BYTES:
            raise OSError(
                errno.EFBIG,
                f"channel policy too large ({st.st_size} bytes > "
                f"{MAX_POLICY_FILE_BYTES}; fail-closed): {path}",
            )
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(MAX_POLICY_FILE_BYTES + 1)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(raw) > MAX_POLICY_FILE_BYTES:
        raise OSError(
            errno.EFBIG,
            f"channel policy too large (> {MAX_POLICY_FILE_BYTES} bytes; "
            f"fail-closed): {path}",
        )
    return raw.decode("utf-8")


def _read_config_text(path: Path) -> str:
    """Прочитать fah.config.yml с лимитом байт (symlink-follow допустим).

    Конфиг — строго оператор-локальный доверенный вход из checkout'а, не из
    registry/PR; лимит всё равно fail-closed до чтения целиком.
    """
    with path.open("rb") as fh:
        raw = fh.read(MAX_CONFIG_FILE_BYTES + 1)
    if len(raw) > MAX_CONFIG_FILE_BYTES:
        raise OSError(
            errno.EFBIG,
            f"config too large (> {MAX_CONFIG_FILE_BYTES} bytes; fail-closed): {path}",
        )
    return raw.decode("utf-8")


def load_policy(path: Path) -> dict[str, ChannelPolicy]:
    """Загрузить strict frozen policy; неизвестные/пропущенные поля = reject."""
    try:
        raw = yaml.safe_load(_read_policy_text(path))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ManualDevMergeError(f"cannot read channel policy {path}: {exc}") from exc
    return parse_policy_document(raw)


def load_policy_text(text: str, *, source: str) -> dict[str, ChannelPolicy]:
    """Распарсить policy из текста (contents API) тем же strict валидатором."""
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ManualDevMergeError(
            f"cannot parse channel policy {source}: {exc}"
        ) from exc
    return parse_policy_document(raw)


def parse_policy_document(raw: Any) -> dict[str, ChannelPolicy]:
    """Строгая схема policy-документа; форма одинакова для файла и API."""
    if not isinstance(raw, dict):
        raise ManualDevMergeError("channel policy должен быть YAML mapping")
    unknown = sorted(set(raw) - TOP_LEVEL_KEYS)
    if unknown:
        raise ManualDevMergeError(f"channel policy: неизвестные поля: {', '.join(unknown)}")
    missing = sorted(TOP_LEVEL_KEYS - set(raw))
    if missing:
        raise ManualDevMergeError(
            f"channel policy: отсутствуют поля: {', '.join(missing)}"
        )
    version = raw["version"]
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        raise ManualDevMergeError(f"unsupported channel policy version: {version!r}")
    if raw["owner"] != OWNER:
        raise ManualDevMergeError(
            f"channel policy owner должен быть {OWNER!r}, got {raw['owner']!r}"
        )
    channels_raw = raw["channels"]
    if not isinstance(channels_raw, dict) or not channels_raw:
        raise ManualDevMergeError("channel policy: channels должен быть непустым mapping")
    policies: dict[str, ChannelPolicy] = {}
    for channel_id, channel_raw in channels_raw.items():
        if not isinstance(channel_id, str):
            raise ManualDevMergeError(
                f"channel policy: channel_id должен быть строкой, got {channel_id!r}"
            )
        key = channel_id
        if key in policies:
            raise ManualDevMergeError(f"duplicate channel_id {key!r}")
        policies[key] = _validate_channel(key, channel_raw)
    return policies


def get_channel(
    policies: dict[str, ChannelPolicy], channel_id: str
) -> ChannelPolicy:
    if not CHANNEL_ID_RE.fullmatch(str(channel_id or "")):
        raise ManualDevMergeError(f"небезопасный channel_id {channel_id!r}")
    policy = policies.get(str(channel_id))
    if policy is None:
        raise ManualDevMergeError(
            f"unknown channel_id {channel_id!r} — merge запрещён (fail-closed)"
        )
    if not policy.enabled:
        raise ManualDevMergeError(
            f"channel {channel_id!r} disabled — merge запрещён до включения bridge"
        )
    return policy


# --------------------------------------------------------------- policy_ref
def is_self_channel(policy: ChannelPolicy) -> bool:
    """Self-канал: policy-PR этого же manage-репо, меняющий policy-файл."""
    return (
        same_repo(policy.repository, MANAGE_REPO)
        and policy.allowed_paths is not None
        and POLICY_FILE in policy.allowed_paths
    )


def normalize_policy_ref(raw: Any) -> str:
    """Нормализовать policy_ref в имя ветки (``refs/heads/x`` -> ``x``).

    Принимаются только branch-refs: tag/прочие ``refs/*`` отклоняются, а
    пустое значение означает default ``main``.  Значение используется как
    ref для git/contents API (данные), но не как shell/expression input.
    После снятия ``refs/heads/`` остаток не может сам начинаться с ``refs/``:
    иначе ``refs/heads/refs/pull/86/head`` превратился бы в ``refs/pull/...``
    и обошёл branch-only allowlist.
    """
    if raw is None:
        return DEFAULT_POLICY_REF
    if not isinstance(raw, str):
        raise ManualDevMergeError(f"policy_ref: ожидается строка, got {raw!r}")
    value = raw.strip()
    if not value:
        return DEFAULT_POLICY_REF
    if value.startswith("refs/heads/"):
        value = value[len("refs/heads/") :]
    elif value.startswith("refs/"):
        raise ManualDevMergeError(
            f"policy_ref {raw!r}: разрешены только branch refs "
            "(refs/heads/...) или имя ветки"
        )
    if value.startswith("refs/"):
        raise ManualDevMergeError(
            f"policy_ref {raw!r}: вложенный refs/ после refs/heads/ запрещён "
            "(только имя branch)"
        )
    if not POLICY_REF_RE.fullmatch(value):
        raise ManualDevMergeError(
            f"policy_ref {raw!r}: небезопасное имя ref "
            "(разрешены только [A-Za-z0-9._/-])"
        )
    if value.endswith("/") or "//" in value or ".." in value or "@{" in value:
        raise ManualDevMergeError(f"policy_ref {raw!r}: небезопасное имя ref")
    if value.endswith(".lock"):
        raise ManualDevMergeError(f"policy_ref {raw!r}: небезопасное имя ref")
    return value


_POLICY_COMPARED_FIELDS = (
    "enabled",
    "repository",
    "base_ref",
    "head_ref",
    "pr",
    "native_checks",
    "issue",
    "issue_repo",
    "allowed_paths",
)


def _policy_field_diffs(
    main_policy: ChannelPolicy, ref_policy: ChannelPolicy
) -> list[str]:
    return [
        f"{name}: main={getattr(main_policy, name)!r}, "
        f"policy_ref={getattr(ref_policy, name)!r}"
        for name in _POLICY_COMPARED_FIELDS
        if getattr(main_policy, name) != getattr(ref_policy, name)
    ]


def _is_disable_transition(
    main_policy: ChannelPolicy, ref_policy: ChannelPolicy
) -> bool:
    """Единственное расхождение -- ``enabled: true→false``.

    Ослабление точечное: включение канала (false→true) и любое изменение
    других сравниваемых полей по-прежнему расходятся с main.  Само по себе
    это ещё не разрешение: отключить можно только мёртвый канал
    (live PR merged/closed), что проверяет :func:`_dead_pr_problem`.
    """
    if not main_policy.enabled or ref_policy.enabled:
        return False
    return all(
        getattr(main_policy, name) == getattr(ref_policy, name)
        for name in _POLICY_COMPARED_FIELDS
        if name != "enabled"
    )


def _dead_pr_problem(gh: Any, policy: ChannelPolicy) -> str | None:
    """Live PR канала через API мёртв (merged/closed)?  None -- да, мёртв.

    GitHub отдаёт merged PR как ``state: closed`` + ``merged_at``, поэтому
    мёртвый -- это ровно ``state == closed`` (merged или closed без merge:
    канал всё равно не может ничего смержить).  Открытый PR, неожиданный
    state, ошибка транспорта или чужой payload возвращают причину отказа:
    policy-волна не может отключить канал с живым PR (fail-closed).
    """
    label = f"{policy.repository}#{policy.pr}"
    path = f"/repos/{policy.repository}/pulls/{policy.pr}"
    try:
        data = _api_get(gh, path, context=f"pulls/{policy.pr}")
    except Exception as exc:  # noqa: BLE001 -- transport/API error fail-closed
        return f"live PR {label} не читается ({type(exc).__name__})"
    if not isinstance(data, dict):
        return f"live PR {label}: неожиданный payload"
    state = str(data.get("state") or "")
    if state == "closed":
        return None
    if state == "open":
        return f"live PR {label} ещё открыт"
    return f"live PR {label}: неожиданный state {state or 'missing'!r}"


def resolve_policy_ref_sha(
    gh: Any,
    policy_ref: str,
    *,
    repository: str = MANAGE_REPO,
) -> str:
    """Резолвить branch ``policy_ref`` в exact commit SHA через git/refs API.

    Contents API по имени ветки читал бы ПОДВИЖНЫЙ ref: между проверкой и
    чтением содержимое ветки может измениться.  Поэтому policy читается по
    exact SHA, а SHA фиксируется в результате для аудита.  Несуществующий
    ref или неожиданный payload -- явная fail-closed ошибка.
    """
    quoted_ref = urllib.parse.quote(policy_ref, safe="/")
    url = f"/repos/{repository}/git/ref/heads/{quoted_ref}"
    try:
        data = gh.get(url)
    except GitHubError as exc:
        raise ManualDevMergeError(
            f"policy_ref {policy_ref!r}: branch ref не найден "
            f"(GitHub {exc.status}) — merge запрещён"
        ) from exc
    except Exception as exc:  # noqa: BLE001 — transport error fail-closed
        raise ManualDevMergeError(
            f"policy_ref {policy_ref!r}: ref не резолвится "
            f"({type(exc).__name__}) — merge запрещён"
        ) from exc
    if not isinstance(data, dict):
        raise ManualDevMergeError(
            f"policy_ref {policy_ref!r}: GitHub вернул неожиданный payload ref"
        )
    returned_ref = str(data.get("ref") or "")
    if returned_ref != f"refs/heads/{policy_ref}":
        raise ManualDevMergeError(
            f"policy_ref {policy_ref!r}: API вернул другой ref "
            f"{returned_ref or 'missing'!r} — merge запрещён"
        )
    obj = data.get("object")
    sha = str((obj or {}).get("sha") or "") if isinstance(obj, dict) else ""
    obj_type = str((obj or {}).get("type") or "") if isinstance(obj, dict) else ""
    if obj_type and obj_type != "commit":
        raise ManualDevMergeError(
            f"policy_ref {policy_ref!r}: ref указывает не на commit "
            f"(type={obj_type!r}) — merge запрещён"
        )
    if not SHA_RE.fullmatch(sha):
        raise ManualDevMergeError(
            f"policy_ref {policy_ref!r}: нет exact commit SHA в ref payload "
            f"(got {sha or 'missing'!r}) — merge запрещён"
        )
    return sha


def _load_policy_blob_at_sha(
    gh: Any,
    sha: str,
    *,
    repository: str,
    label: str,
    source: str,
) -> dict[str, ChannelPolicy]:
    """Прочитать и strict-провалидировать policy-файл на exact commit SHA."""
    quoted_path = urllib.parse.quote(POLICY_FILE, safe="/")
    quoted_sha = urllib.parse.quote(sha, safe="")
    url = f"/repos/{repository}/contents/{quoted_path}?ref={quoted_sha}"
    try:
        data = gh.get(url)
    except GitHubError as exc:
        raise ManualDevMergeError(
            f"{label}: {POLICY_FILE} не читается "
            f"(GitHub {exc.status}) — merge запрещён"
        ) from exc
    except Exception as exc:  # noqa: BLE001 — transport error fail-closed
        raise ManualDevMergeError(
            f"{label}: {POLICY_FILE} не читается "
            f"({type(exc).__name__}) — merge запрещён"
        ) from exc
    raw = _validate_text_blob_contents(data, name=POLICY_FILE)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:  # pragma: no cover — validator уже проверил
        raise ManualDevMergeError(f"{label}: {POLICY_FILE} не UTF-8") from exc
    return load_policy_text(text, source=source)


def load_policy_at_ref(
    gh: Any,
    policy_ref: str,
    *,
    repository: str = MANAGE_REPO,
    policy_ref_sha: str | None = None,
) -> tuple[dict[str, ChannelPolicy], str]:
    """Прочитать policy-файл на exact SHA ветки ``policy_ref``.

    Сначала ref резолвится в commit SHA, затем contents API читается строго по
    этому SHA (не по подвижному имени ветки).  ``policy_ref_sha`` -- уже
    резолвленный SHA (main() фиксирует его в результате до policy-валидации,
    чтобы SHA был в отчёте даже при отказе); если не задан, ref резолвится
    здесь.  Файл только парсится strict-валидатором и никогда не исполняется:
    ветка даёт данные для выбора канала, а код merger'а всегда из main.
    Возвращает ``(policies, sha)``.
    """
    if policy_ref_sha is None:
        sha = resolve_policy_ref_sha(gh, policy_ref, repository=repository)
    else:
        sha = str(policy_ref_sha)
        if not SHA_RE.fullmatch(sha):
            raise ManualDevMergeError(
                f"policy_ref {policy_ref!r}: некорректный pre-resolved SHA "
                f"{sha!r} — merge запрещён"
            )
    return (
        _load_policy_blob_at_sha(
            gh,
            sha,
            repository=repository,
            label=f"policy_ref {policy_ref!r}@{sha}",
            source=f"{repository}@{policy_ref}@{sha}",
        ),
        sha,
    )


def policy_ref_merge_base(
    gh: Any,
    policy_ref: str,
    ref_sha: str,
    *,
    repository: str = MANAGE_REPO,
) -> str:
    """Exact SHA merge-base ветки ``policy_ref`` с main через compare API.

    Нужен, чтобы отличить удаление канала веткой от канала, добавленного в
    main уже ПОСЛЕ ответвления PR (audit #639 p.5): канала, которого не было
    в merge-base, ветка не трогала.  Любая ошибка/неожиданный payload --
    fail-closed (merge запрещён).
    """
    basehead = f"{DEFAULT_POLICY_REF}...{ref_sha}"
    quoted = urllib.parse.quote(basehead, safe=".")
    url = f"/repos/{repository}/compare/{quoted}"
    try:
        data = _api_get(gh, url, context=f"compare {basehead}")
    except GitHubError as exc:
        raise ManualDevMergeError(
            f"policy_ref {policy_ref!r}@{ref_sha}: merge-base с "
            f"{DEFAULT_POLICY_REF} не читается (GitHub {exc.status}) — "
            "merge запрещён"
        ) from exc
    except Exception as exc:  # noqa: BLE001 — transport error fail-closed
        raise ManualDevMergeError(
            f"policy_ref {policy_ref!r}@{ref_sha}: merge-base с "
            f"{DEFAULT_POLICY_REF} не читается ({type(exc).__name__}) — "
            "merge запрещён"
        ) from exc
    if not isinstance(data, dict):
        raise ManualDevMergeError(
            f"policy_ref {policy_ref!r}@{ref_sha}: compare API вернул "
            f"неожиданный payload для merge-base с {DEFAULT_POLICY_REF} — "
            "merge запрещён"
        )
    commit = data.get("merge_base_commit")
    sha = str(commit.get("sha") or "") if isinstance(commit, dict) else ""
    if not SHA_RE.fullmatch(sha):
        raise ManualDevMergeError(
            f"policy_ref {policy_ref!r}@{ref_sha}: compare API не вернул "
            f"exact merge-base SHA с {DEFAULT_POLICY_REF} "
            f"(got {sha or 'missing'!r}) — merge запрещён"
        )
    return sha


def _new_self_channel_shape_problems(
    policy: ChannelPolicy, policy_ref: str
) -> list[str]:
    """Отклонения НОВОГО self-канала от единственной разрешённой формы.

    Запись нового channel_id целиком приходит с ветки PR, поэтому её форма
    фиксирована: manage-репо, база ``main``, ветка -- сам ``policy_ref``,
    enabled, native checks ровно ``test`` и paths ровно policy-файл + этот
    тест.  allowed_paths сравнивается как множество (порядок нормализуется).
    """
    problems: list[str] = []
    if not same_repo(policy.repository, MANAGE_REPO):
        problems.append(
            f"repository: ожидается {MANAGE_REPO!r}, got {policy.repository!r}"
        )
    if policy.base_ref != NEW_SELF_CHANNEL_BASE_REF:
        problems.append(
            f"base_ref: ожидается {NEW_SELF_CHANNEL_BASE_REF!r}, "
            f"got {policy.base_ref!r}"
        )
    if policy.head_ref != policy_ref:
        problems.append(
            f"head_ref: ожидается policy_ref {policy_ref!r}, got {policy.head_ref!r}"
        )
    if not policy.enabled:
        problems.append("enabled: новый self-канал обязан быть enabled")
    if policy.native_checks != NEW_SELF_CHANNEL_NATIVE_CHECKS:
        problems.append(
            f"native_checks: ожидается ровно "
            f"{list(NEW_SELF_CHANNEL_NATIVE_CHECKS)!r}, "
            f"got {list(policy.native_checks)!r}"
        )
    expected_paths = tuple(sorted(NEW_SELF_CHANNEL_ALLOWED_PATHS))
    actual_paths = (
        None if policy.allowed_paths is None else tuple(sorted(policy.allowed_paths))
    )
    if actual_paths != expected_paths:
        problems.append(
            f"allowed_paths: ожидается ровно {list(expected_paths)!r}, "
            f"got {None if actual_paths is None else list(actual_paths)!r}"
        )
    return problems


def resolve_open_pr_number(
    gh: Any, policy: ChannelPolicy, head_sha: str
) -> int:
    """Номер единственного открытого PR на exact head SHA ветки канала.

    Запись нового self-канала ссылается на PR по номеру, но номер -- это
    просто число в YAML с ветки: без сверки с API запись могла бы указать на
    другой (уже доверенный) PR.  Ищем открытые PR по ``head={owner}:{head_ref}``
    и требуем ровно один, у которого совпадают head SHA, head/base repo и
    base ref.  Несуществующий, закрытый, форк или неоднозначный PR -- отказ.
    """
    owner = policy.repository.split("/", 1)[0]
    query = urllib.parse.urlencode(
        {
            "head": f"{owner}:{policy.head_ref}",
            "state": "open",
            "per_page": "100",
        }
    )
    url = f"/repos/{policy.repository}/pulls?{query}"
    try:
        data = gh.get(url)
    except GitHubError as exc:
        raise ManualDevMergeError(
            f"new self-канал {policy.channel_id!r}: pulls API недоступен "
            f"(GitHub {exc.status}) — merge запрещён"
        ) from exc
    except Exception as exc:  # noqa: BLE001 — transport error fail-closed
        raise ManualDevMergeError(
            f"new self-канал {policy.channel_id!r}: pulls API не читается "
            f"({type(exc).__name__}) — merge запрещён"
        ) from exc
    if not isinstance(data, list):
        raise ManualDevMergeError(
            f"new self-канал {policy.channel_id!r}: GitHub вернул неожиданный "
            "payload списка PR — merge запрещён"
        )
    numbers: set[int] = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        if str(item.get("state") or "") != "open":
            continue
        head = item.get("head") or {}
        base = item.get("base") or {}
        if str(head.get("ref") or "") != policy.head_ref:
            continue
        if str(head.get("sha") or "") != head_sha:
            continue
        if (
            str((head.get("repo") or {}).get("full_name") or "").casefold()
            != policy.repository.casefold()
        ):
            continue
        if (
            str((base.get("repo") or {}).get("full_name") or "").casefold()
            != policy.repository.casefold()
        ):
            continue
        if str(base.get("ref") or "") != policy.base_ref:
            continue
        number = item.get("number")
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            continue
        numbers.add(number)
    if not numbers:
        raise ManualDevMergeError(
            f"new self-канал {policy.channel_id!r}: открытый PR "
            f"{policy.repository}#? для {policy.head_ref!r}@{head_sha} "
            "не найден или чужой (fork/другая база) — merge запрещён"
        )
    if len(numbers) != 1:
        raise ManualDevMergeError(
            f"new self-канал {policy.channel_id!r}: неоднозначный head "
            f"{policy.head_ref!r}@{head_sha} — открытые PR "
            f"{sorted(numbers)}; merge запрещён"
        )
    return numbers.pop()


def _validate_new_self_channel(
    gh: Any,
    policy: ChannelPolicy,
    policy_ref: str,
    policy_ref_sha: str,
) -> None:
    """Новый self-канал: строгая форма записи + PR, привязанный к head SHA.

    Вызывается только для channel_id, отсутствующего в main: main-запись --
    доверенный периметр, а новая -- недоверенные данные с ветки PR.
    """
    problems = _new_self_channel_shape_problems(policy, policy_ref)
    if problems:
        raise ManualDevMergeError(
            f"new self-канал {policy.channel_id!r}: недопустимая форма записи "
            f"({'; '.join(problems)}) — merge запрещён"
        )
    actual_pr = resolve_open_pr_number(gh, policy, policy_ref_sha)
    if actual_pr != policy.pr:
        raise ManualDevMergeError(
            f"new self-канал {policy.channel_id!r}: pr={policy.pr} не совпадает "
            f"с открытым PR #{actual_pr} для {policy.head_ref!r}"
            f"@{policy_ref_sha} — merge запрещён"
        )


def _extra_new_channel_problems(
    gh: Any,
    policy: ChannelPolicy,
    policy_ref: str,
    policy_ref_sha: str,
    extra_new: list[str],
) -> list[str]:
    """Extra-каналы легитимны только как часть диффа самого мерджащегося PR.

    Policy-волна добавляет несколько каналов одним PR: ``policy_ref`` -- ветка
    этого PR, и документ на её head содержит dispatched self-канал и остальные
    новые записи.  После merge весь документ попадёт в main, поэтому каждый
    extra-канал пройдёт обычный main-периметр (CI + независимый review), а не
    обойдёт его.  Разрешение поэтому условное: ``policy_ref`` обязан указывать
    ровно на head PR (тот же пин, что :func:`validate_policy_ref_pin`) и PR
    обязан реально менять :data:`POLICY_FILE` (Files API).  Иначе ``policy_ref``
    -- чужая ветка, и её данные не могут авторизовать каналы.
    """
    names = ", ".join(extra_new)
    try:
        pr = get_pr(gh, policy)
    except Exception as exc:  # noqa: BLE001 -- transport/API error fail-closed
        return [
            f"extra-каналы {names}: PR {policy.repository}#{policy.pr} "
            f"не читается ({type(exc).__name__})"
        ]
    head = pr.get("head") or {}
    head_sha = str(head.get("sha") or "") if isinstance(head, dict) else ""
    if head_sha != policy_ref_sha:
        return [
            f"extra-каналы {names}: policy_ref {policy_ref!r}@{policy_ref_sha} "
            f"не совпадает с head PR {head_sha or 'missing'} -- "
            "extra-каналы не из диффа этого PR"
        ]
    try:
        entries = get_pr_files(gh, policy, pr)
    except Exception as exc:  # noqa: BLE001 -- transport/API error fail-closed
        return [
            f"extra-каналы {names}: файлы PR {policy.pr} "
            f"не читаются ({type(exc).__name__})"
        ]
    changed = {str(entry.get("filename") or "") for entry in entries}
    if POLICY_FILE not in changed:
        return [
            f"extra-каналы {names}: PR {policy.pr} не меняет {POLICY_FILE} -- "
            "policy_ref не может авторизовать extra-каналы"
        ]
    return []


def resolve_channel_policy(
    gh: Any,
    main_policies: dict[str, ChannelPolicy],
    channel_id: str,
    policy_ref: Any,
    *,
    policy_ref_sha: str | None = None,
) -> tuple[ChannelPolicy, str | None]:
    """Выбрать канал из policy_ref с fail-closed сверкой против main.

    ``policy_ref == main`` -- обычный путь: локальный checkout main является
    доверенной policy, SHA не резолвится.  Иначе policy читается с exact SHA
    ветки ТОЛЬКО как данные и разрешена лишь для self-канала: любая
    существующая main-запись должна совпадать (единственное исключение --
    ``enabled: true→false`` для канала, чей live PR через API merged/closed:
    policy-волна может отключить мёртвый канал, но не живой), а новый
    channel_id допускается
    только в ровно зафиксированной форме (manage-репо, base ``main``,
    ``head_ref == policy_ref``, ``pr`` -- открытый PR на exact head SHA,
    native checks ровно ``test``, paths ровно policy-файл + этот тест,
    enabled).  Дополнительные новые каналы разрешены только когда policy_ref
    указывает ровно на head мерджащегося PR и этот PR меняет policy-файл
    (см. :func:`_extra_new_channel_problems`); иначе -- отказ.
    Канал, добавленный в main уже после merge-base ветки (audit #639 p.5),
    отсутствовать в policy_ref может: ветка его не трогала.  Отсутствие в
    policy_ref канала, который был на merge-base, -- по-прежнему проблема.
    ``policy_ref_sha`` может быть уже резолвленным SHA ветки (один git/ref GET
    на запуск; вызов без него резолвит ref сам).  Возвращает
    ``(policy, policy_ref_sha)``; SHA -- для аудита результата.
    """
    ref = normalize_policy_ref(policy_ref)
    if ref == DEFAULT_POLICY_REF:
        return get_channel(main_policies, channel_id), None
    ref_policies, ref_sha = load_policy_at_ref(
        gh, ref, policy_ref_sha=policy_ref_sha
    )
    policy = get_channel(ref_policies, channel_id)
    if not is_self_channel(policy):
        raise ManualDevMergeError(
            f"policy_ref {ref!r} разрешён только для self-канала "
            f"(repository={MANAGE_REPO!r} и allowed_paths содержит "
            f"{POLICY_FILE!r}); канал {channel_id!r} обычный"
        )
    if channel_id not in main_policies:
        # Новая запись -- данные с ветки PR: форма фиксирована, а номер PR
        # сверяется с pulls API по exact head SHA (см. _validate_new_self_channel).
        _validate_new_self_channel(gh, policy, ref, ref_sha)
    problems: list[str] = []
    # Audit #639 p.5: канал, добавленный в main уже ПОСЛЕ ответвления
    # policy_ref (нет в merge-base ветки и main), не требует присутствия в
    # ветке -- PR его не трогал, а 3-way merge сохранит main-запись.  Каналы,
    # существовавшие на merge-base, обязаны остаться в policy_ref (удаление
    # веткой по-прежнему проблема).  merge-base и policy на нём читаются
    # лениво и только если в ref чего-то не хватает; любая ошибка -- отказ.
    merge_base_policies: dict[str, ChannelPolicy] | None = None
    if any(known_id not in ref_policies for known_id in main_policies):
        base_sha = policy_ref_merge_base(gh, ref, ref_sha)
        merge_base_policies = _load_policy_blob_at_sha(
            gh,
            base_sha,
            repository=MANAGE_REPO,
            label=f"policy_ref {ref!r}@{ref_sha} merge-base {base_sha}",
            source=f"{MANAGE_REPO}@{DEFAULT_POLICY_REF}@{base_sha}",
        )
    # Кэш live-состояния PR на запуск: дубликаты каналов на один PR не
    # плодят повторные GET.
    dead_pr_cache: dict[tuple[str, int], str | None] = {}
    for known_id, main_policy in main_policies.items():
        ref_policy = ref_policies.get(known_id)
        if ref_policy is None:
            if (
                merge_base_policies is not None
                and known_id not in merge_base_policies
            ):
                continue
            problems.append(f"{known_id}: отсутствует в policy_ref {ref!r}")
            continue
        diffs = _policy_field_diffs(main_policy, ref_policy)
        if diffs:
            if _is_disable_transition(main_policy, ref_policy):
                # Отключение мёртвого канала (live PR merged/closed) -- не
                # ослабление policy: канал уже ничего не может смержить, а
                # запись остаётся аудит-следом.  Включение канала и правка
                # других полей сюда не попадают; живой open PR -- отказ.
                key = (main_policy.repository, main_policy.pr)
                if key not in dead_pr_cache:
                    dead_pr_cache[key] = _dead_pr_problem(gh, main_policy)
                dead_problem = dead_pr_cache[key]
                if dead_problem is None:
                    continue
                diffs = diffs + [dead_problem]
            problems.append(f"{known_id}: " + "; ".join(diffs))
    extra_new = sorted(set(ref_policies) - set(main_policies) - {channel_id})
    if extra_new:
        problems.extend(
            _extra_new_channel_problems(gh, policy, ref, ref_sha, extra_new)
        )
    if problems:
        raise ManualDevMergeError(
            f"policy_ref {ref!r}@{ref_sha} расходится с main — merge запрещён: "
            + "; ".join(problems)
        )
    return policy, ref_sha


def validate_policy_ref_pin(
    policy_ref: str,
    policy_ref_sha: str | None,
    head_sha: str,
    *,
    context: str,
) -> None:
    """policy_ref обязан указывать ровно на head PR, который мержится.

    Policy читается с exact SHA ветки, а merge выполняется по head PR.  Если
    SHA ветки не равен head, policy могла быть прочитана с другого коммита
    (force-push между чтением policy и проверкой PR) -- merge под policy
    другого коммита запрещён (TOCTOU).  Для ``policy_ref == main`` проверка не
    нужна: main -- база PR, а не его head.

    Вызывается дважды: на первом снимке PR (до dispatch meta-review) и
    повторно по свежему git/ref непосредственно перед merge.
    """
    ref = normalize_policy_ref(policy_ref)
    if ref == DEFAULT_POLICY_REF:
        return
    sha = str(policy_ref_sha or "")
    if not SHA_RE.fullmatch(sha):
        raise ManualDevMergeError(
            f"{context}: policy_ref {ref!r} без exact commit SHA — merge запрещён"
        )
    if sha != head_sha:
        raise ManualDevMergeError(
            f"{context}: policy_ref {ref!r}@{sha} не совпадает с head PR "
            f"{head_sha} (force-push ветки policy?) — merge запрещён"
        )


# ----------------------------------------------------------------------- API
def retry_backoff_seconds() -> float:
    """Backoff повтора из env с дефолтом; мусор/отрицательное -- дефолт.

    Env-значение ограничено сверху MAX_RETRY_BACKOFF_SECONDS: ретрай не
    должен превращаться в многочасовое ожидание внутри job.
    """
    raw = os.environ.get(RETRY_BACKOFF_ENV, "").strip()
    if not raw:
        return DEFAULT_RETRY_BACKOFF_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_RETRY_BACKOFF_SECONDS
    if value != value or value < 0:  # NaN или отрицательное
        return DEFAULT_RETRY_BACKOFF_SECONDS
    return min(value, MAX_RETRY_BACKOFF_SECONDS)


def _retry_delay_seconds(error: GitHubError) -> float:
    """Retry-After из ошибки (если клиент его отдал), иначе env-backoff."""
    retry_after = getattr(error, "retry_after", None)
    if (
        isinstance(retry_after, (int, float))
        and not isinstance(retry_after, bool)
        and retry_after >= 0
    ):
        return min(float(retry_after), MAX_RETRY_BACKOFF_SECONDS)
    return retry_backoff_seconds()


def _is_rate_limit_error(error: GitHubError) -> bool:
    """429 всегда; 403 -- только когда тело говорит о rate limit/abuse."""
    if error.status == 429:
        return True
    if error.status == 403:
        body = str(getattr(error, "body", "") or "").casefold()
        return (
            "rate limit" in body
            or "abuse" in body
            or "retry-after" in body
        )
    return False


def _api_get(
    gh: Any,
    path: str,
    *,
    result: dict[str, Any] | None = None,
    context: str = "",
) -> Any:
    """GET с ровно одним повтором на 429/rate-limit 403 и backoff.

    Без этого 429 от GitHub был терминальным failure merger'а, а плотный
    цикл повторов запрещён: один повтор с задержкой (Retry-After, если он
    есть у ошибки, иначе env-backoff) и дальше исходная ошибка.
    """
    attempt = 0
    while True:
        try:
            return gh.get(path)
        except GitHubError as exc:
            if attempt >= API_RETRY_LIMIT or not _is_rate_limit_error(exc):
                raise
            attempt += 1
            delay = _retry_delay_seconds(exc)
            label = context or path
            if result is not None:
                result.setdefault("api_retries", []).append(
                    {
                        "context": label,
                        "status": exc.status,
                        "backoff_seconds": delay,
                    }
                )
            print(
                f"manual_dev_merge: GitHub {exc.status} на {label} — "
                f"повтор {attempt}/{API_RETRY_LIMIT} через {delay:g}s",
                file=sys.stderr,
            )
            time.sleep(delay)


def get_pr(
    gh: Any,
    policy: ChannelPolicy,
    *,
    result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    data = _api_get(
        gh,
        f"/repos/{policy.repository}/pulls/{policy.pr}",
        result=result,
        context=f"pulls/{policy.pr}",
    ) or {}
    if not isinstance(data, dict):
        raise ManualDevMergeError("GitHub вернул неожиданный payload PR")
    return data


def _get_pr_settled(
    gh: Any,
    policy: ChannelPolicy,
    result: dict[str, Any],
    *,
    context: str,
) -> dict[str, Any]:
    """PR с посчитанным mergeability: ограниченные повторы на pending/dirty.

    GitHub отдаёт ``mergeable_state=unknown``/``mergeable=null`` (а иногда
    пустой state при ``mergeable=null``) пока асинхронно считает
    mergeability -- это транзиент, а не «PR не mergeable»: один повтор с
    backoff, затем явный отказ.  ``mergeable_state=dirty`` сразу после
    force-push (rebuild ветки policy-PR) -- тоже транзиент: GitHub ещё не
    пересчитал mergeability и отдаёт устаревший вердикт; для него отдельный
    лимит MERGEABLE_DIRTY_RETRIES с тем же backoff-механизмом.  После
    исчерпания любого лимита -- терминальный ManualDevMergeError как раньше.
    """
    attempt = 0
    dirty_attempt = 0
    while True:
        pr = get_pr(gh, policy, result=result)
        state = str(pr.get("mergeable_state") or "")
        pending = state == "unknown" or (
            not state and pr.get("mergeable") is None
        )
        dirty = state == "dirty"
        if not pending and not dirty:
            return pr
        if pending:
            if attempt >= MERGEABLE_UNKNOWN_RETRIES:
                raise ManualDevMergeError(
                    "PR не mergeable "
                    f"(mergeable_state={state or 'missing'}, "
                    f"mergeable={pr.get('mergeable')!r}) после "
                    f"{MERGEABLE_UNKNOWN_RETRIES} повтора ({context}): GitHub не "
                    "успел посчитать mergeability"
                )
            limit = MERGEABLE_UNKNOWN_RETRIES
            attempt += 1
            retry_number = attempt
        else:
            if dirty_attempt >= MERGEABLE_DIRTY_RETRIES:
                raise ManualDevMergeError(
                    "PR не mergeable "
                    f"(mergeable_state={state or 'missing'}, "
                    f"mergeable={pr.get('mergeable')!r}) после "
                    f"{MERGEABLE_DIRTY_RETRIES} повторов ({context}): "
                    "mergeable_state остался dirty (конфликт или GitHub не "
                    "пересчитал состояние)"
                )
            limit = MERGEABLE_DIRTY_RETRIES
            dirty_attempt += 1
            retry_number = dirty_attempt
        delay = retry_backoff_seconds()
        result.setdefault("mergeable_retries", []).append(
            {"context": context, "state": state or "missing", "backoff_seconds": delay}
        )
        print(
            f"manual_dev_merge: mergeable_state={state or 'missing'} "
            f"({context}) — повтор {retry_number}/{limit} "
            f"через {delay:g}s",
            file=sys.stderr,
        )
        time.sleep(delay)


def _required_checks_not_satisfied_detail(pr: dict[str, Any]) -> str:
    """Детализация ``blocked`` только из уже прочитанных данных PR.

    Отдельный GraphQL/REST-запрос не делается: если в payload PR нет
    ``statusCheckRollup`` (обычный REST ``GET /pulls`` его не отдаёт),
    честно остаётся общий текст без выдуманных имён checks.  Если rollup
    присутствует, перечисляются только те его контексты, которые не
    успешны (CheckRun не ``COMPLETED/SUCCESS``, StatusContext не
    ``SUCCESS``); успешные контексты в список не попадают.
    """
    rollup = pr.get("statusCheckRollup")
    unsatisfied: list[str] = []
    seen: set[str] = set()
    parsed_any = False
    if isinstance(rollup, list):
        for entry in rollup:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or entry.get("context") or "").strip()
            if not name or name in seen:
                continue
            parsed_any = True
            if "state" in entry and "conclusion" not in entry and "status" not in entry:
                state = str(entry.get("state") or "")
                satisfied = state.casefold() == "success"
                detail = state or "missing"
            elif "status" in entry or "conclusion" in entry:
                status = str(entry.get("status") or "")
                conclusion = str(entry.get("conclusion") or "")
                satisfied = (
                    status.casefold() == "completed"
                    and conclusion.casefold() == "success"
                )
                detail = f"{status or 'missing'}/{conclusion or 'none'}"
            else:
                satisfied = False
                detail = "unknown"
            if not satisfied:
                seen.add(name)
                unsatisfied.append(f"{name} ({detail})")
    if unsatisfied:
        return "required checks not satisfied: " + ", ".join(unsatisfied)
    if parsed_any:
        # Rollup доступен и весь успешен: blocked по иной причине, а не
        # по checks — не придумываем недостающие checks.
        return "statusCheckRollup has no unsatisfied checks"
    return "required checks not satisfied"


def validate_pr(
    pr: dict[str, Any],
    policy: ChannelPolicy,
    expected_head_sha: str,
    *,
    allow_blocked: bool = False,
) -> tuple[str, str]:
    """Проверить exact repository/base/head/PR/SHA и reject fork/scope drift.

    ``allow_blocked=True`` используется только для первого снимка: GitHub
    помечает PR как ``blocked``, пока не запущен обязательный meta-review.
    Merger сам отправляет dispatch, поэтому initial ``blocked`` допустим.
    Перед merge (TOCTOU) вызов идёт со значением по умолчанию: принимаются
    только ``clean``/``unstable``.  ``mergeable`` false/null и
    ``dirty``/``unknown`` отклоняются в обоих режимах.
    """
    number = pr.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number != policy.pr:
        raise ManualDevMergeError(
            f"PR number mismatch: policy={policy.pr}, API={number!r}"
        )
    state = str(pr.get("state") or "")
    if state != "open":
        raise ManualDevMergeError(f"PR не открыт (state={state or 'missing'})")
    if pr.get("merged") or pr.get("merged_at"):
        raise ManualDevMergeError("PR уже смержен")
    if bool(pr.get("draft")):
        raise ManualDevMergeError("draft PR нельзя merge в manual-channel")

    base = pr.get("base") or {}
    head = pr.get("head") or {}
    base_repo = str((base.get("repo") or {}).get("full_name") or "")
    head_repo = str((head.get("repo") or {}).get("full_name") or "")
    if base_repo.casefold() != policy.repository.casefold():
        raise ManualDevMergeError(
            f"base repo mismatch: expected {policy.repository}, got {base_repo or 'missing'}"
        )
    if head_repo.casefold() != policy.repository.casefold():
        raise ManualDevMergeError(
            f"head repo mismatch/fork: expected {policy.repository}, got {head_repo or 'missing'}"
        )
    base_ref = str(base.get("ref") or "")
    head_ref = str(head.get("ref") or "")
    if base_ref != policy.base_ref:
        raise ManualDevMergeError(
            f"base ref mismatch: expected {policy.base_ref!r}, got {base_ref!r}"
        )
    if head_ref != policy.head_ref:
        raise ManualDevMergeError(
            f"head ref mismatch: expected {policy.head_ref!r}, got {head_ref!r}"
        )

    head_sha = str(head.get("sha") or "")
    if not SHA_RE.fullmatch(expected_head_sha):
        raise ManualDevMergeError(
            "expected_head_sha должен быть exact 40-символьным lowercase SHA"
        )
    if head_sha != expected_head_sha:
        raise StaleHeadError(expected_head_sha, head_sha)
    base_sha = str(base.get("sha") or "")
    if not SHA_RE.fullmatch(base_sha):
        raise ManualDevMergeError(
            f"у PR нет exact base SHA: got {base_sha or 'missing'}"
        )

    mergeable_state = str(pr.get("mergeable_state") or "")
    allowed_states = (
        INITIAL_MERGEABLE_STATES if allow_blocked else FINAL_MERGEABLE_STATES
    )
    if mergeable_state not in allowed_states:
        if mergeable_state == "blocked":
            raise ManualDevMergeError(
                "PR не mergeable (mergeable_state=blocked): blocked ("
                + _required_checks_not_satisfied_detail(pr)
                + ")"
            )
        raise ManualDevMergeError(
            f"PR не mergeable (mergeable_state={mergeable_state or 'missing'})"
        )
    if pr.get("mergeable") is not True:
        raise ManualDevMergeError("PR не mergeable")
    return head_sha, base_sha


def validate_pr_context(pr: dict[str, Any], policy: ChannelPolicy) -> None:
    """Для канала без issue reviewer обязан получить title и body PR.

    Issue-less channel intentionally carries its complete task context in the
    PR itself. Empty title/body would leave the independent reviewer without
    evidence and must be rejected before dispatch (and rechecked before merge).
    """
    if policy.issue is not None:
        return
    title = str(pr.get("title") or "").strip()
    body = str(pr.get("body") or "").strip()
    if not title:
        raise ManualDevMergeError(
            "канал без issue требует non-empty PR title — reviewer не получил контекст"
        )
    if not body:
        raise ManualDevMergeError(
            "канал без issue требует non-empty PR body — reviewer не получил контекст"
        )


def list_check_runs(gh: Any, repo: str, sha: str, name: str) -> list[dict[str, Any]]:
    """Все check runs с точным именем на указанном commit; все страницы."""
    runs: list[dict[str, Any]] = []
    page = 1
    query = urllib.parse.urlencode(
        {
            "check_name": name,
            "filter": "all",
            "per_page": "100",
            "page": str(page),
        }
    )
    while True:
        data = _api_get(
            gh,
            f"/repos/{repo}/commits/{sha}/check-runs?{query}",
            context=f"check-runs {name}@{sha[:12]}",
        ) or {}
        if not isinstance(data, dict):
            raise ManualDevMergeError("GitHub вернул неожиданный payload check runs")
        page_runs = data.get("check_runs") or []
        if not isinstance(page_runs, list):
            raise ManualDevMergeError("GitHub вернул неожиданный payload check runs")
        runs.extend(run for run in page_runs if isinstance(run, dict))
        if len(page_runs) < 100:
            break
        page += 1
        if page > MAX_CHECK_RUN_PAGES:
            raise ManualDevMergeError("слишком много страниц check runs")
        query = urllib.parse.urlencode(
            {
                "check_name": name,
                "filter": "all",
                "per_page": "100",
                "page": str(page),
            }
        )
    return runs


def _run_id(run: dict[str, Any]) -> int:
    try:
        return int(run.get("id") or 0)
    except (TypeError, ValueError):
        return 0


def _run_app_id(run: dict[str, Any]) -> int:
    try:
        return int((run.get("app") or {}).get("id") or 0)
    except (TypeError, ValueError):
        return 0


def native_check_verdict(
    gh: Any,
    policy: ChannelPolicy,
    head_sha: str,
    *,
    reviewer_app_id: int,
    manage_app_id: int,
) -> dict[str, Any]:
    """Native checks: exact name/SHA, success, App не reviewer/manager."""
    details: dict[str, Any] = {}
    for name in policy.native_checks:
        runs = [
            run
            for run in list_check_runs(gh, policy.repository, head_sha, name)
            if str(run.get("name") or "") == name
            and str(run.get("head_sha") or "") == head_sha
        ]
        if not runs:
            raise ManualDevMergeError(
                f"native check {name!r} на exact SHA {head_sha[:12]} не найден"
            )
        latest = max(runs, key=_run_id)
        app_id = _run_app_id(latest)
        status = str(latest.get("status") or "")
        conclusion = str(latest.get("conclusion") or "")
        details[name] = {
            "id": _run_id(latest),
            "app_id": app_id,
            "status": status,
            "conclusion": conclusion,
        }
        if app_id <= 0:
            raise ManualDevMergeError(
                f"native check {name!r}: App identity отсутствует — provenance неизвестен"
            )
        if app_id in (reviewer_app_id, manage_app_id):
            raise ManualDevMergeError(
                f"native check {name!r}: App {app_id} совпадает с reviewer/manager"
            )
        if status != "completed" or conclusion != "success":
            raise ManualDevMergeError(
                f"native check {name!r} неуспешен ({status}/{conclusion or 'none'})"
            )
    return details


def get_pr_files(
    gh: Any, policy: ChannelPolicy, pr: dict[str, Any]
) -> list[dict[str, Any]]:
    """Полный список файлов PR; count из PR payload обязан совпасть."""
    entries: list[dict[str, Any]] = []
    page = 1
    while True:
        data = gh.get(
            f"/repos/{policy.repository}/pulls/{policy.pr}/files?per_page=100&page={page}"
        ) or []
        if not isinstance(data, list):
            raise ManualDevMergeError("GitHub вернул неожиданный payload файлов PR")
        entries.extend(item for item in data if isinstance(item, dict))
        if len(data) < 100:
            break
        page += 1
        if page > MAX_FILE_PAGES:
            raise ManualDevMergeError("слишком много страниц файлов PR")
    expected_count = pr.get("changed_files")
    if (
        isinstance(expected_count, bool)
        or not isinstance(expected_count, int)
        or expected_count <= 0
    ):
        raise ManualDevMergeError(
            f"PR changed_files отсутствует или имеет неожиданный тип: "
            f"{expected_count!r}"
        )
    if expected_count != len(entries):
        raise ManualDevMergeError(
            f"неполный список файлов PR: API={len(entries)}, PR={expected_count}"
        )
    return entries


def _validate_text_blob_contents(
    data: Any, *, name: str
) -> bytes:
    """Contents payload обязан быть именно текстовым file blob на этом пути.

    Возвращает декодированные байты после всех проверок.

    Любая неожиданность (не dict, не file, submodule, не base64, ``size``
    не совпал с декодированным содержимым, пустой/слишком большой blob,
    не строгий UTF-8 или NUL) — reject: отсутствующий patch нельзя
    заменять непроверяемым содержимым.
    """
    if not isinstance(data, dict):
        raise ManualDevMergeError(
            f"file {name!r}: GitHub contents вернул неожиданный payload — merge запрещён"
        )
    if data.get("submodule_git_url") or str(data.get("type") or "") != "file":
        raise ManualDevMergeError(
            f"file {name!r}: contents blob не является обычным текстовым файлом "
            f"(type={str(data.get('type') or 'missing')!r}) — merge запрещён"
        )
    data_path = data.get("path")
    if data_path is not None and str(data_path) != name:
        raise ManualDevMergeError(
            f"file {name!r}: contents path mismatch ({str(data_path)!r}) — merge запрещён"
        )
    if str(data.get("encoding") or "").casefold() != "base64":
        raise ManualDevMergeError(
            f"file {name!r}: contents encoding "
            f"{str(data.get('encoding') or 'missing')!r} не base64 — merge запрещён"
        )
    content = data.get("content")
    if not isinstance(content, str) or not content.strip():
        raise ManualDevMergeError(
            f"file {name!r}: contents blob пустой/отсутствует — merge запрещён"
        )
    declared_size = data.get("size")
    if (
        isinstance(declared_size, int)
        and not isinstance(declared_size, bool)
        and declared_size > MAX_TEXT_BLOB_BYTES
    ):
        raise ManualDevMergeError(
            f"file {name!r}: contents blob слишком большой "
            f"({declared_size} > {MAX_TEXT_BLOB_BYTES}) — merge запрещён"
        )
    try:
        raw = base64.b64decode("".join(content.split()), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ManualDevMergeError(
            f"file {name!r}: contents blob не является валидным base64 — merge запрещён"
        ) from exc
    if not raw:
        raise ManualDevMergeError(
            f"file {name!r}: contents blob пустой — merge запрещён"
        )
    if len(raw) > MAX_TEXT_BLOB_BYTES:
        raise ManualDevMergeError(
            f"file {name!r}: contents blob слишком большой "
            f"({len(raw)} > {MAX_TEXT_BLOB_BYTES}) — merge запрещён"
        )
    if (
        isinstance(declared_size, int)
        and not isinstance(declared_size, bool)
        and declared_size != len(raw)
    ):
        raise ManualDevMergeError(
            f"file {name!r}: contents size mismatch "
            f"(declared={declared_size}, decoded={len(raw)}) — merge запрещён"
        )
    binary_image_ext = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".avif"}
    ext = Path(name).suffix.casefold()
    if b"\x00" in raw:
        if ext not in binary_image_ext:
            raise ManualDevMergeError(
                f"file {name!r}: contents blob содержит NUL и не является текстовым файлом "
                "— merge запрещён"
            )
        return raw
    try:
        raw.decode("utf-8")  # strict: UnicodeDecodeError недопустим как текст
    except UnicodeDecodeError as exc:
        if ext in binary_image_ext:
            # Бинарный image-ассет (не текст): patch от GitHub отсутствует,
            # но файл явно разрешён policy allowed_paths и имеет image-расширение.
            return raw
        raise ManualDevMergeError(
            f"file {name!r}: contents blob не является строгим UTF-8 — merge запрещён"
        ) from exc
    return raw


def _fetch_text_blob_at_head_sha(
    gh: Any, policy: ChannelPolicy, head_sha: str, name: str
) -> None:
    """Скачать/проверить текстовый blob через contents API на exact SHA."""
    if not SHA_RE.fullmatch(str(head_sha or "")):
        raise ManualDevMergeError(
            f"file {name!r}: нет exact head SHA для contents fallback — merge запрещён"
        )
    quoted_path = urllib.parse.quote(name, safe="/")
    quoted_ref = urllib.parse.quote(str(head_sha), safe="")
    url = f"/repos/{policy.repository}/contents/{quoted_path}?ref={quoted_ref}"
    try:
        data = gh.get(url)
    except GitHubError as exc:
        raise ManualDevMergeError(
            f"file {name!r}: GitHub не отдал textual patch, а contents blob "
            f"на exact SHA недоступен (GitHub {exc.status}) — merge запрещён"
        ) from exc
    except Exception as exc:  # noqa: BLE001 — transport error fail-closed
        raise ManualDevMergeError(
            f"file {name!r}: GitHub не отдал textual patch, а contents blob "
            f"на exact SHA не читается ({type(exc).__name__}) — merge запрещён"
        ) from exc
    _validate_text_blob_contents(data, name=name)


def check_file_entries(
    entries: list[dict[str, Any]],
    *,
    gh: Any = None,
    policy: ChannelPolicy | None = None,
    head_sha: str | None = None,
) -> list[str]:
    """Literal paths + безопасный diff entry; никаких path aliases/rename.

    Отсутствующий patch у added/modified допустим только как замена на
    contents blob на exact head SHA (``gh``+``policy``+``head_sha`` все
    заданы) и только после строгой текстовой валидации blob.  Без них —
    прежний fail-closed reject.  Rename/copy и запрещённые patch markers
    (mode/binary/submodule) проверяются до любого fallback и не ослаблены.
    """
    if not entries:
        raise ManualDevMergeError("PR пустой — нечего merge")
    names: list[str] = []
    for entry in entries:
        name = _normalize_literal_path(
            str(entry.get("filename") or ""), context="PR files"
        )
        status = str(entry.get("status") or "")
        if status not in ALLOWED_FILE_STATUSES:
            raise ManualDevMergeError(
                f"file {name!r}: status {status or 'missing'!r} не поддерживается"
            )
        if entry.get("previous_filename"):
            raise ManualDevMergeError(
                f"file {name!r}: rename/copy запрещены (previous_filename)"
            )
        if status in ("added", "modified"):
            patch = entry.get("patch")
            if not isinstance(patch, str) or not patch.strip():
                if gh is None or policy is None or head_sha is None:
                    raise ManualDevMergeError(
                        f"file {name!r}: GitHub не отдал textual patch — merge запрещён"
                    )
                _fetch_text_blob_at_head_sha(gh, policy, head_sha, name)
            else:
                # Маркеры живут только в заголовках диффа (начало строки).
                # Подстрока внутри content-строк (+/−/пробел) — данные файла
                # (например, тесты на сами маркеры), а не binary/mode-сигнал.
                patch_lines = patch.splitlines()
                for marker in BAD_PATCH_MARKERS:
                    if any(line.startswith(marker) for line in patch_lines):
                        raise ManualDevMergeError(
                            f"file {name!r}: patch содержит запрещённый marker {marker!r}"
                        )
        if name in names:
            raise ManualDevMergeError(f"duplicate PR path {name!r}")
        names.append(name)
    return names


def _immune_review_enabled() -> bool:
    """``immune_review.enabled`` из fah.config.yml (default true).

    Секция опциональна; отсутствие файла/секции = default true. Присутствующая
    секция обязана быть mapping с единственным ключом ``enabled`` (bool):
    мусор — fail-closed ошибка (не тихий выбор режима).
    """
    try:
        doc = yaml.safe_load(IMMUNE_REVIEW_CONFIG_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return True
    except (OSError, yaml.YAMLError) as exc:
        raise ManualDevMergeError(
            f"immune_review: cannot read {IMMUNE_REVIEW_CONFIG_FILE}: {exc}"
        ) from exc
    if not isinstance(doc, dict) or doc.get("immune_review") is None:
        return True
    section = doc.get("immune_review")
    if not isinstance(section, dict) or set(section) - {"enabled"}:
        raise ManualDevMergeError(
            "immune_review: section must be a mapping with only 'enabled'"
        )
    if "enabled" not in section:
        return True
    enabled = section["enabled"]
    if not isinstance(enabled, bool):
        raise ManualDevMergeError(
            f"immune_review: enabled must be a boolean, got {enabled!r}"
        )
    return enabled


_IMMUNE_VERDICT_RE = re.compile(r"^Immune verdict: (approve|reject)$", re.MULTILINE)


def _review_immune_verdict(run: dict[str, Any]) -> str:
    """``Immune verdict`` из metadata-блока summary (ДО ``diff_truncated:``).

    Контракт fah-verify ``_publish``: ровно одна строка
    ``Immune verdict: approve|reject`` в metadata-блоке. Причины после маркера
    недоверенны и вердиктом не считаются. Нет строки/несколько/битая — ``""``
    (unavailable: панель не подтверждала вердикт; fail-closed — не approve).
    """
    _, summary = _review_output_texts(run)
    marker = summary.find(_METADATA_END_MARKER)
    if marker < 0:
        return ""
    matches = _IMMUNE_VERDICT_RE.findall(summary[:marker])
    if len(matches) != 1:
        return ""
    return str(matches[0])


def _require_immune_panel_approval(
    run: dict[str, Any] | None,
    *,
    head_sha: str,
    reviewer_app_id: int,
    result: dict[str, Any],
    context: str,
) -> None:
    """Immune-touching PR: панель Harness² обязана дать approve на exact head.

    Привязка — тот же контракт, что у meta-review success: check run
    ``meta-review`` от reviewer App, exact head SHA, completed success,
    fah-verify details_url (уже проверено ``review_verdict``) + ровно одна
    строка ``Immune verdict: approve`` в metadata-блоке summary. Reject/
    отсутствие/недоступность панели — НЕ terminal reject и НЕ silent pass, а
    deferral: retryable-ошибка (повтор прогона на том же SHA).
    """
    if (
        not isinstance(run, dict)
        or str(run.get("status") or "") != "completed"
        or str(run.get("conclusion") or "") != "success"
        or str(run.get("head_sha") or "") != head_sha
        or _run_app_id(run) != reviewer_app_id
        or not _review_details_url_ok(str(run.get("details_url") or ""))
    ):
        result["immune_panel"] = {"verdict": "unavailable", "context": context}
        raise ManualDevMergeError(
            "immune-панель Harness²: нет валидного meta-review success на exact "
            f"head {head_sha[:12]} ({context}; immune_verdict=unavailable) -- "
            "merge отложен (retryable)"
        )
    verdict = _review_immune_verdict(run)
    if verdict == "approve":
        result["immune_touch"] = True
        result["immune_verdict"] = "approve"
        return
    result["immune_panel"] = {
        "verdict": verdict or "unavailable",
        "context": context,
        "run_id": _run_id(run),
    }
    raise ManualDevMergeError(
        "immune-панель Harness² не подтвердила approve на exact head "
        f"{head_sha[:12]} ({context}; immune_verdict={verdict or 'unavailable'}; "
        f"{_review_run_ref(run)}) -- merge отложен (retryable)"
    )


def check_path_policy(names: list[str], policy: ChannelPolicy) -> list[str]:
    """Exact-set path policy + immune paths.

    Возвращает список затронутых immune-путей (пустой, если PR их не трогает).
    immune_review.enabled=false — прежний hard ban по пути (ManualDevMergeError).
    enabled=true (default) — hard reject снят: непустой список обязывает
    merge-путь потребовать approve Harness²-панели на exact head
    (``_require_immune_panel_approval``); молчаливый проход невозможен.
    """
    offenders = [
        name
        for name in names
        if name.casefold() in IMMUNE_PATH_EXACT
        or any(name.casefold().startswith(prefix) for prefix in IMMUNE_PATH_PREFIXES)
    ]
    immune_offenders: list[str] = []
    if offenders:
        if not _immune_review_enabled():
            raise ManualDevMergeError(
                "PR затрагивает immune-пути (manage-settings/verify): "
                + ", ".join(sorted(offenders))
            )
        immune_offenders = sorted(offenders)
    if policy.allowed_paths is None:
        return immune_offenders
    actual = set(names)
    expected = set(policy.allowed_paths)
    if actual != expected:
        missing = sorted(expected - actual)
        extra = sorted(actual - expected)
        details: list[str] = []
        if missing:
            details.append("missing=" + ", ".join(missing))
        if extra:
            details.append("extra=" + ", ".join(extra))
        raise ManualDevMergeError(
            "path scope mismatch: "
            + "; ".join(details or ["sets differ"])
            + "; allowed="
            + ", ".join(sorted(policy.allowed_paths))
        )
    return immune_offenders


# --------------------------------------------------------------------- pause
def _parse_pause_value(value: Any, *, source: str) -> bool:
    text = str(value or "").strip().lower()
    if text == "true":
        return True
    if text == "false":
        return False
    raise ManualDevMergeError(
        f"pause state {source}: неизвестное значение {value!r} — merge запрещён"
    )


def pause_state(
    gh: Any,
    policy: ChannelPolicy,
    *,
    explicit_value: str | None,
    fallback_gh: Any | None = None,
) -> tuple[bool, str]:
    """Trusted manage value + target variable; unknown/missing = fail-closed.

    ``fallback_gh`` -- необязательный второй клиент (App) для чтения
    target-переменной, когда основной токен (GITHUB_TOKEN workflow'а)
    привязан к другому repository и получает 403/404. Используется ТОЛЬКО
    для GET variables: variables относятся к actions-разрешению, которое
    есть у App, но не у GITHUB_TOKEN за пределами своего репо.
    """
    if explicit_value is None or not str(explicit_value).strip():
        raise ManualDevMergeError(
            f"pause state {PAUSE_VARIABLE}: trusted manage-repo value отсутствует"
        )
    manage_paused = _parse_pause_value(
        explicit_value, source="manage-repo workflow variable"
    )
    variable_path = f"/repos/{policy.repository}/actions/variables/{PAUSE_VARIABLE}"
    try:
        data = gh.get(variable_path) or {}
    except GitHubError as exc:
        if fallback_gh is not None and exc.status in (403, 404):
            try:
                data = fallback_gh.get(variable_path) or {}
            except GitHubError as fallback_exc:
                if manage_paused and fallback_exc.status in (403, 404):
                    return True, (
                        f"manage-repo={explicit_value!r}; target-repo variable "
                        f"unavailable ({fallback_exc.status})"
                    )
                message = (
                    f"pause state {PAUSE_VARIABLE} в {policy.repository} неизвестен "
                    f"(GitHub {fallback_exc.status}) — merge запрещён"
                )
                if fallback_exc.status in (403, 404):
                    raise PauseUnknownError(message, fallback_exc.status) from fallback_exc
                raise ManualDevMergeError(message) from fallback_exc
        elif manage_paused and exc.status in (403, 404):
            return True, (
                f"manage-repo={explicit_value!r}; target-repo variable unavailable "
                f"({exc.status})"
            )
        else:
            message = (
                f"pause state {PAUSE_VARIABLE} в {policy.repository} неизвестен "
                f"(GitHub {exc.status}) — merge запрещён"
            )
            if exc.status in (403, 404):
                raise PauseUnknownError(message, exc.status) from exc
            raise ManualDevMergeError(message) from exc
    if not isinstance(data, dict):
        raise ManualDevMergeError(
            f"pause state {PAUSE_VARIABLE} в {policy.repository}: неожиданный payload"
        )
    target_value = data.get("value")
    if target_value is None:
        raise ManualDevMergeError(
            f"pause state {PAUSE_VARIABLE} в {policy.repository} не задан — unknown"
        )
    target_paused = _parse_pause_value(
        target_value, source=f"target repo {policy.repository}"
    )
    paused = manage_paused or target_paused
    source = (
        f"manage-repo={str(explicit_value).strip()!r}; "
        f"target repo={str(target_value).strip()!r}"
    )
    return paused, source


# -------------------------------------------------------------------- review
def _review_details_url_ok(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(str(url or ""))
    except ValueError:
        return False
    if parsed.scheme != "https" or parsed.netloc.casefold() != "github.com":
        return False
    prefix = f"/{VERIFY_REPO}/actions/runs/"
    if not parsed.path.startswith(prefix):
        return False
    run_id = parsed.path[len(prefix) :]
    return bool(run_id) and run_id.isdigit() and int(run_id) > 0


def review_runs_for_sha(
    runs: list[dict[str, Any]],
    head_sha: str,
    reviewer_app_id: int,
    baseline_ids: set[int],
) -> list[dict[str, Any]]:
    """Только новые runs reviewer App на exact SHA."""
    return [
        run
        for run in runs
        if str(run.get("name") or "") == REVIEW_CHECK_NAME
        and str(run.get("head_sha") or "") == head_sha
        and _run_id(run) not in baseline_ids
        and _run_app_id(run) == reviewer_app_id
    ]


_VERDICT_RE = re.compile(r"verdict\W{0,4}(unavailable|reject)\b")
# Вердикт относится к ПРЕЖНЕМУ head (force-push во время review): это не
# content reject -- замечаний к содержимому нет, нужен новый прогон на новом
# head.  Маркеры -- точные фразы fah-verify, а не общее слово "stale".
_STALE_MARKERS = (
    "head changed during review",
    "not valid for the current head",
    "stale head",
)
_REVIEW_RETRY_CLASSES = ("stale", "unavailable")


def _review_output_texts(run: dict[str, Any]) -> tuple[str, str]:
    output = run.get("output")
    if not isinstance(output, dict):
        return "", ""
    return str(output.get("title") or ""), str(output.get("summary") or "")


_BASE_LINE_RE = re.compile(r"^Base: ([0-9a-f]{40})$", re.MULTILINE)
_METADATA_END_MARKER = "diff_truncated:"


def _review_base_sha(run: dict[str, Any]) -> str | None:
    """Base SHA из metadata-блока summary fah-verify; ``None`` при отклонении.

    Контракт публикации (fah-verify ``_publish``): ровно одна строка
    ``Base: <40 lowercase hex>`` ДО ``diff_truncated:``.  Причины вердикта
    печатаются после metadata-блока и недоверенны -- Base-строка оттуда не
    читается, поэтому prompt-injection в reason не может подделать привязку
    reuse к другому base.  Нет маркера/строки, несколько строк, битый SHA --
    всё это ``None``: reuse запрещён, fresh dispatch продолжает работать.
    """
    _, summary = _review_output_texts(run)
    marker = summary.find(_METADATA_END_MARKER)
    if marker < 0:
        return None
    matches = _BASE_LINE_RE.findall(summary[:marker])
    if len(matches) != 1:
        return None
    return matches[0]


def _review_is_unavailable(run: dict[str, Any]) -> bool:
    """Completed ``failure`` именно с verdict unavailable, а не reject.

    Признак берётся только из ``output.title``/``output.summary`` уже
    прочитанного check run: слово ``unavailable`` в title
    (``meta-review: reviewer unavailable``), ``verdict ... unavailable``
    в summary (``Verdict: `unavailable` `` у fah-verify) либо фраза
    ``reviewer unavailable`` в summary fallback-прогона.  Явный reject
    (``reject`` в title или ``verdict ... reject`` в summary) всегда
    выигрывает: reject с прозой про unavailable не превращается в
    unavailable и не получает повторный dispatch.
    """
    if str(run.get("status") or "") != "completed":
        return False
    if str(run.get("conclusion") or "") != "failure":
        return False
    title, summary = _review_output_texts(run)
    title_l = title.casefold()
    summary_l = summary.casefold()
    if "reject" in title_l:
        return False
    match = _VERDICT_RE.search(summary_l)
    if match is not None and match.group(1) == "reject":
        return False
    if "unavailable" in title_l:
        return True
    if match is not None and match.group(1) == "unavailable":
        return True
    return "reviewer unavailable" in summary_l


def _review_is_stale(run: dict[str, Any]) -> bool:
    """Completed ``failure`` с маркером «вердикт не для текущего head».

    Такой run -- не reject по содержанию: reviewer сам говорит, что вердикт
    устарел после смены head.  Кешировать его как reject нельзя (иначе новый
    head навсегда заблокирован), а повторять на этом SHA имеет смысл только
    пока head действительно не сдвинулся (см. merge-функцию).
    """
    if str(run.get("status") or "") != "completed":
        return False
    if str(run.get("conclusion") or "") != "failure":
        return False
    title, summary = _review_output_texts(run)
    text = f"{title}\n{summary}".casefold()
    return any(marker in text for marker in _STALE_MARKERS)


def _review_is_reject(run: dict[str, Any]) -> bool:
    """Completed ``failure`` без unavailable/stale-признака -- именно reject."""
    return (
        str(run.get("status") or "") == "completed"
        and str(run.get("conclusion") or "") == "failure"
        and not _review_is_unavailable(run)
        and not _review_is_stale(run)
    )


def _review_class(run: dict[str, Any] | None) -> str:
    """Класс вердикта для JSON-отчёта: stale/unavailable/reject/..."""
    if not isinstance(run, dict):
        return "missing"
    if _review_is_stale(run):
        return "stale"
    if _review_is_unavailable(run):
        return "unavailable"
    if _review_is_reject(run):
        return "reject"
    return str(run.get("conclusion") or run.get("status") or "unknown")


def _append_review_class(result: dict[str, Any], cls: str) -> None:
    """Добавить класс в историю (без дублей подряд): stale не теряется."""
    history = result.setdefault("review_class_history", [])
    if not history or history[-1] != cls:
        history.append(cls)


def _mark_stale_head(result: dict[str, Any], error: StaleHeadError) -> None:
    """Зафиксировать stale-класс в результате: не reject и не cached reject."""
    result["review_class"] = "stale"
    _append_review_class(result, "stale")
    result["review_head_changed"] = {
        "expected": error.expected,
        "actual": error.actual,
    }


def _review_retry_class(run: dict[str, Any] | None) -> str | None:
    """Класс, для которого разрешён ровно один повтор: stale/unavailable."""
    cls = _review_class(run)
    return cls if cls in _REVIEW_RETRY_CLASSES else None


def _record_review_class(
    result: dict[str, Any], run: dict[str, Any] | None, *, ok: bool
) -> str:
    """Записать класс вердикта в результат; stale ещё и в лог решения.

    История классов сохраняется: после успешного повтора ``review_class``
    становится ``approved``, но предшествующий ``stale`` остаётся видимым в
    ``review_class_history`` -- никакой тихой подмены класса.
    """
    cls = "approved" if ok else _review_class(run)
    result["review_class"] = cls
    _append_review_class(result, cls)
    if cls == "stale":
        print(
            "manual_dev_merge: meta-review class=stale "
            f"(вердикт для другого head): {result.get('review') or ''}",
            file=sys.stderr,
        )
    return cls


def _review_run_ref(run: dict[str, Any]) -> str:
    return (
        f"check id={_run_id(run)}, "
        f"details_url={str(run.get('details_url') or 'missing')}"
    )


def _record_review_run(result: dict[str, Any], run: dict[str, Any] | None) -> None:
    """Записать id/url последнего рассмотренного meta-review run в результат."""
    if not isinstance(run, dict):
        return
    result["review_run_id"] = _run_id(run)
    result["review_details_url"] = str(run.get("details_url") or "")


def review_verdict(
    runs: list[dict[str, Any]],
    head_sha: str,
    reviewer_app_id: int,
    baseline_ids: set[int],
) -> tuple[bool, str, dict[str, Any] | None]:
    """Latest NEW trusted run: exact SHA + success + fah-verify details_url."""
    candidates = review_runs_for_sha(
        runs, head_sha, reviewer_app_id, baseline_ids
    )
    if not candidates:
        return False, "новый meta-review от reviewer App на exact SHA не найден", None
    latest = max(candidates, key=_run_id)
    status = str(latest.get("status") or "")
    conclusion = str(latest.get("conclusion") or "")
    details_url = str(latest.get("details_url") or "")
    if status != "completed":
        return False, f"новый meta-review ещё не завершён ({status})", latest
    if conclusion != "success":
        if _review_is_stale(latest):
            kind = "stale"
        elif _review_is_unavailable(latest):
            kind = "unavailable"
        elif _review_is_reject(latest):
            kind = "reject"
        else:
            kind = conclusion or "none"
        return False, (
            f"новый meta-review неуспешен ({conclusion or 'none'}); "
            f"verdict={kind}, {_review_run_ref(latest)}"
        ), latest
    if not _review_details_url_ok(details_url):
        return False, (
            "новый meta-review имеет неверный details_url: ожидается workflow run "
            f"в {VERIFY_REPO}, got {details_url!r}"
        ), latest
    return True, (
        f"новый meta-review=success (App {reviewer_app_id}, exact SHA, "
        f"details_url={details_url})"
    ), latest


def _review_reuse_candidate(
    runs: list[dict[str, Any]],
    head_sha: str,
    reviewer_app_id: int,
    base_sha: str,
) -> tuple[dict[str, Any] | None, str]:
    """Latest meta-review success на exact head с тем же base SHA.

    Reuse -- единственное исключение из baseline-правила «старый success не
    evidence», и только для ТОГО ЖЕ base SHA: approve относится к diff'у
    head..base, при сдвиге base он недействителен.  Кандидат -- только самый
    свежий reviewer run на exact head: более поздний reject/unavailable/stale
    не прячется за старым success'ом.  Требования те же, что у fresh-вердикта
    (completed success, reviewer App, exact head, fah-verify details_url),
    плюс опубликованный ``Base``, равный текущему base SHA.  Отсутствие Base
    (ревьюер до контракта PR-M2) = нет reuse.

    Возвращает ``(run, reason)``; ``reason`` -- наблюдаемая причина решения
    (``reused`` или почему reuse запрещён) для JSON-отчёта.
    """
    if not SHA_RE.fullmatch(str(base_sha or "")):
        return None, "base-sha-missing"
    existing = review_runs_for_sha(runs, head_sha, reviewer_app_id, set())
    if not existing:
        return None, "no-review-run"
    latest = max(existing, key=_run_id)
    if str(latest.get("status") or "") != "completed":
        return None, "latest-not-completed"
    if str(latest.get("conclusion") or "") != "success":
        return None, "latest-not-success"
    if not _review_details_url_ok(str(latest.get("details_url") or "")):
        return None, "latest-details-url-invalid"
    published_base = _review_base_sha(latest)
    if published_base is None:
        return None, "latest-base-missing"
    if published_base != base_sha:
        return None, "latest-base-mismatch"
    return latest, "reused"


# --------------------------------------------------------------- review-fix
def _secret_values(gh: Any) -> list[str]:
    """Значения секретов, которые нельзя печатать: токен клиента + env.

    Сами значения никуда не пишутся: список живёт только в памяти и
    используется для маскирования текста.  Длинные значения уходят первыми,
    чтобы вложенный секрет не остался частично после замены короткого.
    """
    values: set[str] = set()
    token = str(getattr(gh, "token", "") or "")
    if token:
        values.add(token)
    for name, value in os.environ.items():
        if not value or len(value) < 8:
            continue
        if _SECRET_ENV_RE.search(name):
            values.add(value)
    return sorted(values, key=len, reverse=True)


def _mask_review_text(text: str, secrets: list[str]) -> str:
    """Redact известных секретов и типовых токен-форм из текста meta-review."""
    out = str(text or "")
    for secret in secrets:
        out = redact_secret_value(out, secret)
    for pattern, replacement in _MASK_PATTERNS:
        out = pattern.sub(replacement, out)
    return out


def _truncate_review_text(
    text: str, limit: int = REVIEW_FIX_SUMMARY_LIMIT
) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 3].rstrip() + "..."


def _review_fix_points(summary: str) -> list[str]:
    """Reject-пункты: bullet/numbered строки masked-summary, иначе вся сводка."""
    points: list[str] = []
    for line in summary.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if (
            stripped.startswith(("- ", "* ", "• "))
            or re.match(r"^\d+[.)]\s+", stripped)
        ):
            points.append(stripped)
    if not points and summary.strip():
        points = [summary.strip()]
    return points[:REVIEW_FIX_MAX_POINTS]


def _list_pr_commit_shas(gh: Any, policy: ChannelPolicy) -> list[str]:
    """SHA коммитов PR (read-only; для подсчёта прежних сигналов)."""
    shas: list[str] = []
    page = 1
    while page <= REVIEW_FIX_MAX_COMMIT_PAGES:
        data = gh.get(
            f"/repos/{policy.repository}/pulls/{policy.pr}/commits"
            f"?per_page=100&page={page}"
        ) or []
        if not isinstance(data, list):
            raise ManualDevMergeError(
                "GitHub вернул неожиданный payload коммитов PR"
            )
        for item in data:
            if not isinstance(item, dict):
                continue
            sha = str(item.get("sha") or "")
            if SHA_RE.fullmatch(sha) and sha not in shas:
                shas.append(sha)
        if len(data) < 100:
            break
        page += 1
    return shas


def _prior_reject_signals(
    gh: Any,
    policy: ChannelPolicy,
    reviewer_app_id: int,
    current_run_id: int,
) -> int:
    """Сколько reject-вердиктов reviewer App уже было у PR до текущего run.

    Дубли одного check run не считаются (``seen``), текущий run исключён.
    Ошибка чтения любого шага -- исключение: вызывающий решает, что сигнал
    не формируется, но reject-ошибка merger'а от этого не меняется.
    """
    seen: set[int] = set()
    count = 0
    for sha in _list_pr_commit_shas(gh, policy):
        for run in list_check_runs(
            gh, policy.repository, sha, REVIEW_CHECK_NAME
        ):
            run_id = _run_id(run)
            if run_id <= 0 or run_id in seen or run_id == current_run_id:
                continue
            seen.add(run_id)
            if str(run.get("head_sha") or "") != sha:
                continue
            if _run_app_id(run) != reviewer_app_id:
                continue
            if _review_is_reject(run):
                count += 1
    return count


def build_review_fix_spec(
    policy: ChannelPolicy,
    head_sha: str,
    review_run: dict[str, Any],
    *,
    prior_signals: int,
    secrets: list[str],
    base_sha: str | None = None,
) -> dict[str, Any]:
    """Masked task-спека для следующего прогона на ветке PR (issue не нужен).

    Содержит exact head/base, masked title/summary/points, ordinal и cap.
    ``base_sha`` -- реальный base PR: core подставляет head только при
    отсутствии base, а work отвергает base==head, поэтому врать нельзя.
    Текст всегда проходит redaction и обрезается: artifact не должен нести
    ни секретов, ни неограниченной простыни ревью.
    """
    title, summary = _review_output_texts(review_run)
    masked_title = _truncate_review_text(
        _mask_review_text(title, secrets).strip()
    )
    masked_summary = _truncate_review_text(
        _mask_review_text(summary, secrets).strip()
    )
    ordinal = max(0, int(prior_signals)) + 1
    capped = ordinal > REVIEW_FIX_MAX_SIGNALS
    spec = {
        "version": REVIEW_FIX_SPEC_VERSION,
        "kind": "review-fix-spec",
        "emitted": True,
        "repo": policy.repository,
        "pr": policy.pr,
        "head_sha": head_sha,
        "head_ref": policy.head_ref,
        "review_run_id": _run_id(review_run),
        # Канон task-spec: downstream-потребитель (core) ждёт ``details_url``;
        # source-поле check run'а называется так же, маппинг не нужен.
        "details_url": str(review_run.get("details_url") or ""),
        "title": masked_title,
        "summary": masked_summary,
        "points": _review_fix_points(masked_summary),
        "signal_ordinal": ordinal,
        "cap": REVIEW_FIX_MAX_SIGNALS,
        "capped": capped,
        "instruction": REVIEW_FIX_INSTRUCTION,
        # spec-only: issue-less режима agent.yml пока нет, поэтому merger
        # ничего не запускает и ничего не мутирует.
        "action": "cap-reached" if capped else "spec-only",
    }
    if isinstance(base_sha, str) and base_sha:
        spec["base_sha"] = base_sha
    return spec


def maybe_emit_review_fix_spec(
    gh: Any,
    policy: ChannelPolicy,
    head_sha: str,
    review_run: dict[str, Any] | None,
    result: dict[str, Any],
    *,
    reviewer_app_id: int,
    base_sha: str | None = None,
) -> dict[str, Any] | None:
    """Best-effort: на reject собрать спеку; только чтения, ноль мутаций.

    No-op для approve, unavailable и failure без замечаний (пустые
    title/summary).  При достигнутом cap сигнал не формируется: возвращается
    None, а в ``result`` остаётся только короткая отметка ``emitted: false``
    (summary/points/details не сохраняются).  Любая ошибка подготовки не
    превращает reject в другую ошибку: она пишется в ``result``, а сигнал
    просто не формируется.
    """
    if not isinstance(review_run, dict) or not _review_is_reject(review_run):
        return None
    title, summary = _review_output_texts(review_run)
    if not title.strip() and not summary.strip():
        return None
    try:
        secrets = _secret_values(gh)
        prior = _prior_reject_signals(
            gh, policy, reviewer_app_id, _run_id(review_run)
        )
        spec = build_review_fix_spec(
            policy,
            head_sha,
            review_run,
            prior_signals=prior,
            secrets=secrets,
            base_sha=base_sha,
        )
    except Exception as exc:  # noqa: BLE001 -- reject остаётся reject'ом
        result["review_fix_spec"] = {
            "emitted": False,
            "error": f"{type(exc).__name__}: {str(exc)[:200]}",
        }
        return None
    if spec.get("capped"):
        result["review_fix_spec"] = {
            "emitted": False,
            "capped": True,
            "cap": REVIEW_FIX_MAX_SIGNALS,
            "signal_ordinal": spec["signal_ordinal"],
        }
        return None
    result["review_fix_spec"] = spec
    return spec


def _review_fix_error_suffix(signal: dict[str, Any] | None) -> str:
    """Хвост к reject-ошибке по записи ``review_fix_spec`` из результата."""
    if not isinstance(signal, dict):
        return ""
    if signal.get("capped"):
        return (
            f"; review-fix cap {REVIEW_FIX_MAX_SIGNALS} на PR исчерпан: "
            "новый сигнал не формируется, нужен разбор владельцем"
        )
    if not signal.get("emitted"):
        return ""
    return (
        f"; review-fix spec сохранена (head {signal.get('head_sha')}, "
        f"пунктов {len(signal.get('points') or [])}, masked): "
        f"{REVIEW_FIX_INSTRUCTION} Прямой агентский прогон на ветке без issue "
        "пока не поддерживается (fah-work agent.yml требует issue) — "
        "спека лежит в результате прогона"
    )


def _reject_error(
    reason: str, signal: dict[str, Any] | None
) -> ManualDevMergeError:
    """Reject-ошибка merger'а; спека переносится только когда она emitted."""
    error = ManualDevMergeError(reason + _review_fix_error_suffix(signal))
    error.content_reject = True
    if isinstance(signal, dict) and signal.get("emitted"):
        error.review_fix_spec = signal
    return error


def _is_content_reject_run(run: dict[str, Any] | None) -> bool:
    """Reject именно по содержанию: failure-вердикт с непустыми замечаниями.

    Пустой output -- сбой workflow, а не замечание к содержимому PR: такому
    сбою соответствует merge-failure signal, а не review-fix spec.
    """
    if not isinstance(run, dict) or not _review_is_reject(run):
        return False
    title, summary = _review_output_texts(run)
    return bool(title.strip() or summary.strip())


# ---------------------------------------------------------- merge-failure
# Сигнал сбоя merge-контура (не content reject).  Поля фиксированы схемой:
# kind/version, PR-контекст, merger run (run_id/details_url), error_class,
# masked reason и уже пройденные этапы.  Никаких issues API вызовов здесь
# нет: создание unconfirmed issue -- задача core-стороны (U3).
DecideFn = Callable[[dict[str, Any], list[dict[str, Any]]], Any]


def _http_status(error: BaseException) -> int | None:
    """HTTP status из cause-цепочки (GitHubError/PauseUnknownError) или None."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        status = getattr(current, "status", None)
        if isinstance(status, int) and not isinstance(status, bool):
            return status
        current = current.__cause__ or current.__context__
    return None


def checked_stages(result: dict[str, Any]) -> list[str]:
    """Этапы merge-контура, уже пройденные к моменту сбоя (по полям result).

    Стабильные метки для downstream triage: список строится по фактическим
    ключам результата, а не по тексту ошибки.
    """
    stages: list[str] = []
    if result.get("policy_ref"):
        stages.append("policy_ref")
    if result.get("repo") and result.get("pr"):
        stages.append("channel")
    if result.get("head_sha"):
        stages.append("head_sha")
    if "pause_source" in result:
        stages.append("pause")
    if "files" in result:
        stages.append("files")
    if "native_checks" in result:
        stages.append("native_checks")
    if result.get("meta_review_dispatched"):
        stages.append("meta_review_dispatch")
    if "review" in result:
        stages.append("meta_review")
    if (
        result.get("merge_attempted")
        or "merge_message" in result
        or "merge_sha" in result
    ):
        stages.append("merge")
    return stages


def _error_class_question() -> list[dict[str, Any]]:
    return [
        {
            "name": "error_class",
            "type": "choice",
            "instructions": (
                "Сбой доверенного merger'а manual-channel PR; reason уже "
                "masked. Классифицируй причину: infra = сломалась "
                "инфраструктура/мердж-система (dispatch, workflow, "
                "нечитаемый pause, кривой payload) и нужен разбор; "
                "retryable = тот же прогон можно безопасно повторить "
                "(таймаут, 429/5xx, сеть); owner = нужно действие владельца "
                "(HARNESS_PAUSED, политика канала, права/токен, конфигурация)."
            ),
            "criteria": list(MERGE_FAILURE_CLASSES),
        }
    ]


def _default_decide() -> DecideFn | None:
    """Ленивый ``decide()`` из decision_model; None, если модуль недоступен."""
    try:
        import decision_model
    except Exception:  # noqa: BLE001 - нет клиента = deterministic fallback
        return None

    def decide(state: dict[str, Any], questions: list[dict[str, Any]]) -> Any:
        return decision_model.decide(
            state, questions, timeout=MERGE_FAILURE_SNAP_TIMEOUT
        )

    return decide


def _snap_error_class(
    state: dict[str, Any], *, decide_fn: DecideFn | None = None
) -> str | None:
    """Snap-решение error_class или None (недоступен/неуверен/мусор)."""
    if os.environ.get(SNAP_DECISIONS_KILL_SWITCH, "").strip() == "0":
        return None
    decide = decide_fn if decide_fn is not None else _default_decide()
    if decide is None:
        return None
    try:
        answers = decide(dict(state), _error_class_question())
    except Exception:  # noqa: BLE001 - недоступность Snap = fallback, не падение
        return None
    if not isinstance(answers, dict):
        return None
    answer = answers.get("error_class")
    if not isinstance(answer, dict):
        return None
    choice = answer.get("choice")
    if choice not in MERGE_FAILURE_CLASSES:
        return None
    confidence = answer.get("confidence")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        return None
    if float(confidence) < MERGE_FAILURE_SNAP_MIN_CONFIDENCE:
        return None
    return str(choice)


def _fallback_error_class(reason: str, *, http_status: int | None) -> str:
    """Детерминированная классификация по маркерам, если Snap недоступен."""
    text = str(reason or "").casefold()
    if any(marker in text for marker in _OWNER_MARKERS):
        return "owner"
    if any(marker in text for marker in _RETRYABLE_MARKERS):
        return "retryable"
    if http_status == 401:
        return "owner"
    if http_status == 429 or (
        http_status is not None and 500 <= http_status <= 599
    ):
        return "retryable"
    # pause 403/404, dispatch 4xx, workflow error, кривой payload: infra.
    return "infra"


def classify_merge_failure(
    reason: str,
    *,
    http_status: int | None = None,
    stage: str = "",
    decide_fn: DecideFn | None = None,
) -> str:
    """``error_class`` для merge-failure signal: Snap, иначе fallback.

    Snap получает только masked reason, HTTP status и метку этапа -- без
    SHA/token/issue-полей.  Ответ Snap принимается лишь для объявленных
    классов и при confidence не ниже порога.
    """
    state = {
        "reason_masked": str(reason or ""),
        "http_status": http_status,
        "stage": stage or "start",
    }
    snap = _snap_error_class(state, decide_fn=decide_fn)
    if snap is not None:
        return snap
    return _fallback_error_class(state["reason_masked"], http_status=http_status)


def _content_reject(error: BaseException, result: dict[str, Any]) -> bool:
    """Content reject уже несёт review-fix spec: сигнал для него не нужен."""
    if bool(getattr(error, "content_reject", False)):
        return True
    spec = getattr(error, "review_fix_spec", None)
    if isinstance(spec, dict) and spec.get("emitted"):
        return True
    record = result.get("review_fix_spec")
    return isinstance(record, dict) and bool(
        record.get("emitted") or record.get("capped")
    )


def _merger_run_context() -> tuple[int, str]:
    """``(run_id, details_url)`` текущего merger-прогона из GitHub Actions env."""
    raw_run = os.environ.get("GITHUB_RUN_ID", "").strip()
    run_id = int(raw_run) if raw_run.isdigit() else 0
    server = os.environ.get("GITHUB_SERVER_URL", "").strip().rstrip("/")
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    details_url = (
        f"{server}/{repo}/actions/runs/{run_id}"
        if run_id > 0 and server and repo
        else ""
    )
    return run_id, details_url


def build_merge_failure_signal(
    error: BaseException,
    result: dict[str, Any],
    *,
    secrets: list[str] | None = None,
    decide_fn: DecideFn | None = None,
) -> dict[str, Any] | None:
    """Структурированный сигнал сбоя merge-контура (кроме content reject).

    Content reject уже несёт ``review-fix-spec`` -- для него возвращается
    None.  Для остальных сбоев (infra/retryable/owner) -- словарь фиксированной
    схемы; issue не создаётся и не мутируется, сигнал живёт только в
    результате прогона (artifact + stdout).  reason проходит тот же redaction
    и обрезку, что и review-fix spec.
    """
    if _content_reject(error, result):
        return None
    if getattr(error, "deferred", False):
        # Отложенный merge (unconfirmed-лейбл на PR): это не merge-failure,
        # отдельный unconfirmed issue не нужен -- лейбл уже стоит.
        return None
    raw_reason = str(result.get("reason") or error or type(error).__name__)
    reason_masked = _truncate_review_text(
        _mask_review_text(raw_reason, list(secrets or [])).strip(),
        MERGE_FAILURE_REASON_LIMIT,
    )
    checked = checked_stages(result)
    http_status = _http_status(error)
    run_id, details_url = _merger_run_context()
    repo, pr, head_sha = _merge_failure_coords(result)
    return {
        "kind": MERGE_FAILURE_SIGNAL_KIND,
        "version": MERGE_FAILURE_SIGNAL_VERSION,
        "repo": repo,
        "pr": pr,
        "head_sha": head_sha,
        "run_id": run_id,
        "details_url": details_url,
        "error_class": classify_merge_failure(
            reason_masked,
            http_status=http_status,
            stage=checked[-1] if checked else "start",
            decide_fn=decide_fn,
        ),
        "reason_masked": reason_masked,
        "checked": checked,
    }


def attach_merge_failure_signal(
    result: dict[str, Any],
    error: BaseException,
    *,
    gh: Any = None,
    decide_fn: DecideFn | None = None,
) -> dict[str, Any] | None:
    """Best-effort: положить сигнал в result; сбой подготовки не меняет ошибку."""
    try:
        signal = build_merge_failure_signal(
            error,
            result,
            secrets=_secret_values(gh),
            decide_fn=decide_fn,
        )
    except Exception:  # noqa: BLE001 - исходная ошибка merger'а важнее сигнала
        return None
    if signal is not None:
        result["merge_failure_signal"] = signal
    return signal


def _core_safe_text(value: Any, limit: int) -> Any:
    """Текст, проходящий лимиты ядра и его secret-name/bearer формы.

    Ядро отклоняет payload целиком, если в тексте есть bearer-форма или
    env-подобное имя секрета (``SUBQ_API_KEY``, ``GH_TOKEN``...), даже когда
    это просто упоминание имени в ревью. Merger заменяет такие формы на
    ``REDACTED`` (сама замена не матчится регексами ядра), убирает
    управляющие символы кроме ``\\n``/``\\t`` (ядро их тоже отклоняет) и
    обрезает текст до лимита ядра. Иные причины отказа ядра (секрет-значение
    вида private key) здесь не воспроизводятся: их merger не генерирует,
    а при появлении ядро откажет явно, без эха значения.
    """
    if not isinstance(value, str):
        return value
    text = CORE_REVIEW_FIX_CONTROL_RE.sub(" ", value)
    text = CORE_REVIEW_FIX_BEARER_RE.sub(CORE_REDACTED, text)
    text = CORE_REVIEW_FIX_SECRET_NAME_RE.sub(CORE_REDACTED, text)
    return text[:limit]


def _review_fix_first_line(text: str) -> str:
    """Первая непустая строка -- как core для title/summary merger-спеки."""
    for line in text.splitlines():
        line = line.strip()
        if line:
            return line
    return ""


def _core_text(value: Any, limit: int) -> str:
    """Текст спеки в форме core: строка, лимит, без secret-name/bearer форм."""
    text = _core_safe_text(value, limit)
    return text if isinstance(text, str) else ""


def _core_details_url(value: Any) -> str | None:
    """details_url в форме core: null или http(s) URL без пробелов/контроля."""
    if not isinstance(value, str):
        return None
    url = value.strip()
    if (
        not url
        or len(url) > CORE_REVIEW_FIX_URL_LIMIT
        or not url.startswith(("https://", "http://"))
        or any(ch.isspace() or ord(ch) < 32 for ch in url)
    ):
        return None
    return url


def _review_fix_dispatch_payload(spec: dict[str, Any]) -> dict[str, Any]:
    """Canonical review-fix payload для fah-core: 6 top-level свойств.

    GitHub отклоняет repository_dispatch с 422 «No more than 10 properties
    are allowed», если в client_payload больше десяти top-level ключей.
    Плоская merger-форма ядра (``REVIEW_FIX_MERGER_KEYS``) требует 17
    обязательных ключей (+ необязательный base_sha) и в лимит не влезает
    никогда. Core принимает и canonical-форму (``REVIEW_FIX_PAYLOAD_KEYS``):
    {repo, pr, head_sha, head_ref, base_sha, spec}, где spec --
    {title, summary, points, instruction, capped, review_run_id, details_url}.
    Все обязательные значения merger-спеки сохраняются: details_url ->
    spec.details_url, остальные поля 1:1. Тексты нормализуются под лимиты и
    secret-формы валидатора ядра (иначе событие отклоняется целиком).
    """
    title = _core_text(spec.get("title"), CORE_REVIEW_FIX_TITLE_LIMIT)
    summary = _core_text(spec.get("summary"), CORE_REVIEW_FIX_SUMMARY_LIMIT)
    if not title.strip():
        # Core merger-shape: title -- первая непустая строка title, иначе summary.
        title = _core_text(
            _review_fix_first_line(summary), CORE_REVIEW_FIX_TITLE_LIMIT
        )
    raw_points = spec.get("points")
    points: list[str] = []
    if isinstance(raw_points, list):
        for point in raw_points:
            text = _core_text(point, CORE_REVIEW_FIX_POINT_LIMIT)
            if text.strip():
                points.append(text)
    run_id = spec.get("review_run_id")
    if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id <= 0:
        # Ядро принимает только null или положительный id.
        run_id = None
    capped = spec.get("capped")
    return {
        "repo": spec.get("repo"),
        "pr": spec.get("pr"),
        "head_sha": spec.get("head_sha"),
        "head_ref": spec.get("head_ref"),
        "base_sha": spec.get("base_sha"),
        "spec": {
            "title": title,
            "summary": summary,
            "points": points,
            "instruction": _core_text(
                spec.get("instruction"), CORE_REVIEW_FIX_INSTRUCTION_LIMIT
            ),
            "capped": capped if isinstance(capped, bool) else False,
            "review_run_id": run_id,
            "details_url": _core_details_url(spec.get("details_url")),
        },
    }


def _core_repo_valid(repo: Any) -> bool:
    """owner/name по форме ядра: regex + те же отказы, что у core."""
    if (
        not isinstance(repo, str)
        or CORE_REVIEW_FIX_REPO_RE.fullmatch(repo) is None
    ):
        return False
    owner, name = repo.split("/", 1)
    # Те же отказы, что у ядра: path-сегменты, .git-хвост, вырожденные
    # имена и owner с хвостом '-'/'.' не считаются координатами.
    return (
        ".." not in repo
        and name not in (".", "..")
        and not name.endswith(".git")
        and not owner.endswith(("-", "."))
        and not name.endswith(".")
    )


def _positive_int(value: Any) -> int:
    """Положительный int (bool не считается), иначе 0."""
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return int(value)
    return 0


def _channel_id_pr(channel_id: Any, repo: str) -> int:
    """PR из channel_id только при однозначной границе slug/pr, иначе 0.

    channel_id генерируется как ``<slug(repo)>-<pr>`` (channel_gen).  Когда
    repo известен, граница известна: остаток после ``<slug>-`` обязан быть
    ровно положительным числом без ведущих нулей.  ``core-385b``,
    ``core-docs-277`` (для fah-core) или чужой префикс не разбираются --
    номер PR не угадывается.
    """
    if not isinstance(channel_id, str) or not _core_repo_valid(repo):
        return 0
    name = repo.split("/", 1)[1]
    slug = "core" if repo == CORE_REPO else name
    # fah-core исторически встречается и как core-N, и как fah-core-N.
    for prefix in dict.fromkeys((slug, name)):
        marker = prefix + "-"
        if not channel_id.startswith(marker):
            continue
        rest = channel_id[len(marker) :]
        if rest.isdigit():
            number = int(rest)
            # Ведущие нули и ноль не считаются номером PR.
            if number > 0 and str(number) == rest:
                return number
    return 0


def _merge_failure_coords(result: dict[str, Any]) -> tuple[str, int, str]:
    """(repo, pr, head) сигнала из достоверно известного контекста merger'а.

    До резолва PR result уже несёт workflow-входы: ``lane`` (канонический
    owner/repo канала), ``channel_id`` и ``expected_head_sha``.  Fallback
    допускается только для значений, проходящих ту же строгую валидацию
    ядра, и только когда они подтверждены контекстом: repo -- канонический
    lane, pr -- channel_id с однозначной границей относительно этого repo,
    head -- exact expected_head_sha.  Неоднозначное значение остаётся
    пустым: сигнал с невалидными координатами по-прежнему не отправляется.
    """
    repo_raw = result.get("repo")
    repo = str(repo_raw) if _core_repo_valid(repo_raw) else ""
    # Точный pr принимается только вместе с точным repo: пара из разных
    # источников не подтверждена.
    pr = _positive_int(result.get("pr")) if repo else 0
    if not repo:
        lane = result.get("lane")
        if (
            isinstance(lane, str)
            and lane == lane.strip()
            and LANE_RE.fullmatch(lane)
            and _core_repo_valid(lane)
        ):
            repo = lane
    if not pr:
        pr = _channel_id_pr(result.get("channel_id"), repo)
    head = result.get("head_sha")
    if not (isinstance(head, str) and SHA_RE.fullmatch(head)):
        expected = result.get("expected_head_sha")
        head = (
            expected
            if isinstance(expected, str) and SHA_RE.fullmatch(expected)
            else ""
        )
    return repo, pr, str(head or "")


def _merge_failure_coords_valid(signal: dict[str, Any]) -> bool:
    """Координаты сигнала должны проходить строгую валидацию ядра.

    До резолва канала result пуст (repo='', pr=0, head=''), и отправка такого
    сигнала только делает job merge-failure в fah-core красным без триажа.
    """
    repo = signal.get("repo")
    pr = signal.get("pr")
    head = signal.get("head_sha")
    return (
        _core_repo_valid(repo)
        and isinstance(pr, int)
        and not isinstance(pr, bool)
        and pr > 0
        and isinstance(head, str)
        and CORE_REVIEW_FIX_SHA_RE.fullmatch(head) is not None
    )


def _review_fix_head_ref_valid(ref: Any) -> bool:
    """head_ref по правилам core (git check-ref-format, без shell).

    Зеркало ``_review_fix_ref`` из core dispatch.py: merger обязан отсеять
    невалидную ветку ДО отправки, иначе ядро отклонит событие целиком и job
    станет красным без полезного сигнала.
    """
    if not isinstance(ref, str):
        return False
    value = ref
    if not value or len(value) > 255 or value == "@":
        return False
    if any(
        ord(ch) < 32 or ch == "\x7f" or ch in " ~^:?*[\\" for ch in value
    ):
        return False
    if ".." in value or "@{" in value or "//" in value:
        return False
    if value.startswith(("/", "-", ".")) or value.endswith(("/", ".")):
        return False
    for part in value.split("/"):
        if not part or part.startswith(".") or part.endswith((".", ".lock")):
            return False
    return True


def _review_fix_coords_valid(spec: dict[str, Any]) -> bool:
    """repo/pr/head_sha/head_ref/base_sha спеки проходят валидацию ядра.

    Core валидирует их до запуска work-контура; невалидные координаты =
    отклонённое событие и красный job, поэтому merger проверяет их сам
    (сигнал при этом не отправляется).  ``base_sha`` обязателен и не равен
    head: work review_fix_run отвергает base==head как «нечего чинить».
    """
    head = spec.get("head_sha")
    base = spec.get("base_sha")
    pr = spec.get("pr")
    return (
        _core_repo_valid(spec.get("repo"))
        and isinstance(pr, int)
        and not isinstance(pr, bool)
        and pr > 0
        and isinstance(head, str)
        and CORE_REVIEW_FIX_SHA_RE.fullmatch(head) is not None
        and _review_fix_head_ref_valid(spec.get("head_ref"))
        and isinstance(base, str)
        and CORE_REVIEW_FIX_SHA_RE.fullmatch(base) is not None
        and base != head
    )


def _dispatch_error_text(gh: Any, exc: Exception) -> str:
    """Текст сбоя dispatch для лога: маскируем секреты, payload не эхуем."""
    return _truncate_review_text(
        _mask_review_text(str(exc), _secret_values(gh)), limit=200
    )


def _record_forward_failure(result: dict[str, Any], event: str) -> None:
    """Явный retryable-маркер недоставленного сигнала (payload не пишем).

    Merger уже завершился failure, но доставка сигнала -- отдельная попытка:
    её сбой должен быть виден train'у как retryable, иначе дедуп review-fix
    по записи «merger уже диспатчился» больше не повторит отправку для этого
    SHA. В artifact попадают только класс ошибки и имена событий.
    """
    entry = result.get(FORWARD_ERROR_FIELD)
    if not isinstance(entry, dict):
        entry = {}
    events = entry.get("events")
    events = [str(item) for item in events] if isinstance(events, list) else []
    if event and event not in events:
        events.append(event)
    entry["error_class"] = FORWARD_ERROR_CLASS
    entry["events"] = events
    result[FORWARD_ERROR_FIELD] = entry
    # Верхнеуровневый error_class -- простой явный маркер для читателей
    # артефакта; merge_train при forward_error предпочитает его же.
    result["error_class"] = FORWARD_ERROR_CLASS


def mt_review_fix_ledger_state(
    gh: Any,
    policy: ChannelPolicy,
    head_sha: str,
) -> dict[str, Any]:
    """Ledger-reader merge_train (lazy import): {active, done, reason}.

    Прямой импорт merge_train в manual_dev_merge невозможен (цикл:
    merge_train импортирует manual_dev_merge), поэтому reader подгружается
    в момент вызова -- только из TOCTOU-гейта merge-пути. Конфиг/пороги
    берутся из fah.config.yml (review_fix) внутри reader'а; ошибка чтения
    там же fail-closed (active=True).
    """
    from merge_train import review_fix_ledger_state

    return review_fix_ledger_state(gh, policy, head_sha)


def _live_pr_head(gh: Any, repo: str, pr: int) -> str | None:
    """Live head SHA PR или None, если прочитать не удалось.

    Stale-guard перед review-fix dispatch: спека несёт exact head, а ветка
    могла уехать между reject и отправкой. Dispatch на устаревший head
    гарантированно даёт красный прогон (workflow сверяет exact head), поэтому
    лучше не отправлять вовсе: новый head получит собственное ревью.
    Ошибка чтения не отменяет dispatch -- workflow всё равно сверит head сам.
    """
    try:
        data = gh.get(f"/repos/{repo}/pulls/{pr}")
    except Exception as exc:  # noqa: BLE001 - guard best-effort, решает workflow
        print(
            "manual_dev_merge: live head PR не прочитан "
            f"({type(exc).__name__}) -- dispatch без stale-сверки",
            file=sys.stderr,
        )
        return None
    if not isinstance(data, dict):
        return None
    head = data.get("head") or {}
    if not isinstance(head, dict):
        return None
    sha = head.get("sha")
    return sha if isinstance(sha, str) and sha else None


def _review_fix_config_defaults() -> dict[str, Any]:
    """``review_fix`` из fah.config.yml; нет файла/секции -- пусто.

    Зеркало _config_retry_defaults merge_train.py: конфиг несёт только имена
    env и дефолты. Ошибка чтения не роняет merger -- встроенные дефолты.
    """
    try:
        doc = yaml.safe_load(_read_config_text(REVIEW_FIX_CONFIG_FILE))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
        print(
            f"manual_dev_merge: WARNING {REVIEW_FIX_CONFIG_FILE}: {exc} -- "
            "review_fix гейты используют встроенные дефолты",
            file=sys.stderr,
        )
        return {}
    section = doc.get("review_fix") if isinstance(doc, dict) else None
    return dict(section) if isinstance(section, dict) else {}


def _review_fix_fresh_window(env: Mapping[str, str] | None = None) -> float:
    """Окно REBUILD_FRESH_MINUTES: env важнее config-дефолта; cap 24ч.

    Мусорное/отрицательное значение игнорируется с warning -- действует
    встроенный дефолт (паттерн merge_train._float_setting).
    """
    source: Mapping[str, str] = os.environ if env is None else env
    config = _review_fix_config_defaults()
    raw = source.get(REVIEW_FIX_REBUILD_FRESH_ENV)
    if raw is None or str(raw).strip() == "":
        raw = config.get(REVIEW_FIX_REBUILD_FRESH_ENV)
    if raw is None or str(raw).strip() == "":
        return DEFAULT_REVIEW_FIX_REBUILD_FRESH_MINUTES
    try:
        value = float(str(raw).strip())
    except ValueError:
        value = -1.0
    if value != value or value < 0 or value > MAX_REVIEW_FIX_FRESH_WINDOW_MINUTES:
        print(
            f"manual_dev_merge: WARNING {REVIEW_FIX_REBUILD_FRESH_ENV}="
            f"{raw!r} некорректен (нужно число >= 0, <= "
            f"{MAX_REVIEW_FIX_FRESH_WINDOW_MINUTES:.0f}) -- используется "
            f"default {DEFAULT_REVIEW_FIX_REBUILD_FRESH_MINUTES}",
            file=sys.stderr,
        )
        return DEFAULT_REVIEW_FIX_REBUILD_FRESH_MINUTES
    return value


def _review_fix_commit_age_minutes(
    gh: Any, repo: str, head_sha: str
) -> float | None:
    """Возраст committer date head-коммита в минутах; None -- не читается."""
    try:
        data = gh.get(f"/repos/{repo}/commits/{head_sha}")
    except Exception:  # noqa: BLE001 - guard best-effort, решает workflow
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
    return max(0.0, (time.time() - stamp.timestamp()) / 60.0)


def _ac_commit_markers() -> tuple[str, ...]:
    """Маркеры lifecycle-коммитов из auto_channel (lazy import, один источник).

    auto_channel импортирует manual_dev_merge, поэтому прямой import наверху
    дал бы цикл; здесь он безопасен -- вызывается только из forward-гейта.
    При недоступности модуля гейт деградирует к «маркеров нет» (None-ветку
    решает свежесть-окно ниже).
    """
    try:
        from auto_channel import AC_COMMIT_MARKERS
    except Exception:  # noqa: BLE001 -- гейт best-effort, решает workflow
        return ()
    return AC_COMMIT_MARKERS


def _head_carries_lifecycle_markers(
    gh: Any, repo: str, head_sha: str
) -> bool | None:
    """True, если head-коммит собран auto-channel lifecycle.

    Проверяются маркеры-константы коммитов из auto_channel.py
    (единый источник имён: AC_COMMIT_MARKERS) в subject и body коммита.
    None -- коммит не прочитан (гейт не блокирует: решит workflow/core).
    """
    try:
        data = gh.get(f"/repos/{repo}/commits/{head_sha}")
    except Exception:  # noqa: BLE001 - guard best-effort, решает workflow
        return None
    if not isinstance(data, dict):
        return None
    commit = data.get("commit")
    message = (
        str((commit or {}).get("message") or "")
        if isinstance(commit, dict)
        else ""
    )
    if not message:
        return None
    return any(marker in message for marker in _ac_commit_markers())


def forward_failure_events(gh: Any, result: dict[str, Any]) -> list[str]:
    """Best-effort отправка сигналов сбоя в fah-core (repository_dispatch).

    Замыкает T127-контур на стороне отправителя: reject review'а кладёт
    ``review_fix_spec`` в результат merger'а, прочие сбои -- ``merge_failure_signal``;
    без этой отправки сигнал живёт только в артефакте прогона, и review-fix
    в fah-work никогда не стартует (ядро слушает repository_dispatch).
    Ровно один сигнал за прогон: приоритет у review-fix (content reject);
    merge-failure для content-reject не дублируется (build_merge_failure_signal
    для него возвращает None, но защита стоит и здесь). Сбой отправки НЕ меняет
    исход merger'а (fail уже зафиксирован в result/exit code), но НЕ молчит:
    ``_record_forward_failure`` пишет retryable-маркер в result, и train может
    повторить merger в пределах cap'а. Payload и секреты не логируются.
    """
    forwarded: list[str] = []
    if gh is None:
        return forwarded
    spec = result.get("review_fix_spec")
    signal = result.get("merge_failure_signal")
    if isinstance(spec, dict) and spec.get("emitted") is True:
        if not _review_fix_coords_valid(spec):
            print(
                "manual_dev_merge: review-fix spec без валидных координат "
                "(repo/pr/head_sha/head_ref) -- dispatch пропущен",
                file=sys.stderr,
            )
            return forwarded
        live_head = _live_pr_head(gh, spec["repo"], spec["pr"])
        if live_head is not None and live_head != spec["head_sha"]:
            print(
                "manual_dev_merge: review-fix dispatch пропущен: live head "
                f"{live_head[:12]} != spec head {spec['head_sha'][:12]} "
                "(ветка уехала; новый head ревьюится заново)",
                file=sys.stderr,
            )
            return forwarded
        # Ledger-freshness guard (гонка 26.12): спека несёт reject-вердикт по
        # head, который auto-channel lifecycle мог пересобрать (force-push),
        # а PR -- смержить во время review-fix прогона. Head с lifecycle-
        # маркерами в коммите или committer date моложе окна
        # HARNESS_REVIEW_FIX_REBUILD_FRESH_MINUTES -- ветка вот-вот уедет:
        # dispatch не отправляется, новый head получит собственное ревью.
        marker_hit = _head_carries_lifecycle_markers(
            gh, spec["repo"], spec["head_sha"]
        )
        if marker_hit:
            print(
                "manual_dev_merge: review-fix dispatch пропущен: head "
                f"{spec['head_sha'][:12]} собран auto-channel lifecycle "
                "(rebuild/refresh) -- ветка сейчас пересобирается",
                file=sys.stderr,
            )
            return forwarded
        fresh_window = _review_fix_fresh_window()
        commit_age = _review_fix_commit_age_minutes(
            gh, spec["repo"], spec["head_sha"]
        )
        if commit_age is not None and commit_age < fresh_window:
            print(
                "manual_dev_merge: review-fix dispatch пропущен: head "
                f"{spec['head_sha'][:12]} моложе окна свежести rebuild "
                f"({commit_age:.1f}m < {fresh_window:.0f}m) -- возможна "
                "пересборка ветки в процессе",
                file=sys.stderr,
            )
            return forwarded
        try:
            gh.post(
                f"/repos/{CORE_REPO}/dispatches",
                {
                    "event_type": REVIEW_FIX_DISPATCH_EVENT,
                    "client_payload": _review_fix_dispatch_payload(spec),
                },
            )
        except Exception as exc:  # noqa: BLE001 - исход reject важнее форварда
            _record_forward_failure(result, REVIEW_FIX_DISPATCH_EVENT)
            print(
                f"manual_dev_merge: dispatch {REVIEW_FIX_DISPATCH_EVENT} "
                f"в {CORE_REPO} не удался: {type(exc).__name__}: "
                f"{_dispatch_error_text(gh, exc)}",
                file=sys.stderr,
            )
        else:
            forwarded.append(REVIEW_FIX_DISPATCH_EVENT)
        return forwarded
    if isinstance(signal, dict) and signal:
        if not _merge_failure_coords_valid(signal):
            print(
                "manual_dev_merge: merge-failure signal без валидных "
                "координат (repo/pr/head_sha) -- dispatch пропущен",
                file=sys.stderr,
            )
            return forwarded
        try:
            gh.post(
                f"/repos/{CORE_REPO}/dispatches",
                {
                    "event_type": MERGE_FAILURE_DISPATCH_EVENT,
                    "client_payload": signal,
                },
            )
        except Exception as exc:  # noqa: BLE001 - исход сбоя важнее форварда
            _record_forward_failure(result, MERGE_FAILURE_DISPATCH_EVENT)
            print(
                f"manual_dev_merge: dispatch {MERGE_FAILURE_DISPATCH_EVENT} "
                f"в {CORE_REPO} не удался: {type(exc).__name__}: "
                f"{_dispatch_error_text(gh, exc)}",
                file=sys.stderr,
            )
        else:
            forwarded.append(MERGE_FAILURE_DISPATCH_EVENT)
    return forwarded


def dispatch_meta_review(
    gh: Any,
    policy: ChannelPolicy,
    head_sha: str,
    *,
    stream: int | None = None,
    assumed_busy: list[int] | None = None,
    fallback_streams: str | None = None,
) -> None:
    """Отправить manual-channel payload в fah-verify с issue-контекстом.

    ``stream``/``assumed_busy``/``fallback_streams`` — опциональная
    metadata параллельных потоков ревью (схема владельца 2026-12-17):
    выбор свободного потока делает вызывающий код; при ``stream=None``
    payload остаётся совместимым со старым ревьюером (полей нет).
    """
    client_payload: dict[str, Any] = {
        "repo": policy.repository,
        "pr": policy.pr,
        "head_sha": head_sha,
        "mode": "manual-channel",
        "channel_id": policy.channel_id,
    }
    # Пустой issue_number=0 в repository_dispatch нельзя отправлять: workflow
    # reviewer'а трактует непустую строку "0" как неполный issue-контекст.
    # Для канала без issue оба поля просто отсутствуют.
    if policy.issue is not None and policy.issue_repo is not None:
        client_payload["issue_repo"] = policy.issue_repo
        client_payload["issue_number"] = policy.issue
    client_payload.update(
        stream_payload_fields(stream, assumed_busy, fallback_streams)
    )
    payload = {
        "event_type": REVIEW_CHECK_NAME,
        "client_payload": client_payload,
    }
    try:
        gh.post(f"/repos/{VERIFY_REPO}/dispatches", payload)
    except GitHubError as exc:
        raise ManualDevMergeError(
            f"dispatch manual-channel meta-review в {VERIFY_REPO} не удался "
            f"(GitHub {exc.status}) — merge запрещён"
        ) from exc
    except Exception as exc:  # noqa: BLE001 — transport error also fail-closed
        raise ManualDevMergeError(
            f"dispatch manual-channel meta-review в {VERIFY_REPO} не удался "
            f"({type(exc).__name__}: {str(exc)[:200]}) — merge запрещён"
        ) from exc


def wait_for_fresh_review(
    gh: Any,
    policy: ChannelPolicy,
    head_sha: str,
    *,
    reviewer_app_id: int,
    baseline_ids: set[int],
    timeout: float,
    poll: float,
) -> tuple[bool, str, dict[str, Any] | None]:
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        runs = list_check_runs(
            gh, policy.repository, head_sha, REVIEW_CHECK_NAME
        )
        ok, reason, run = review_verdict(
            runs, head_sha, reviewer_app_id, baseline_ids
        )
        if ok:
            return True, reason, run
        if run is not None and str(run.get("status") or "") == "completed":
            return False, reason, run
        if time.monotonic() >= deadline:
            return False, f"таймаут ожидания fresh meta-review: {reason}", run
        time.sleep(max(0.01, poll))


def _record_review_stream(
    result: dict[str, Any],
    stream: int | None,
    busy: list[int] | None,
    fallbacks: str | None,
) -> None:
    """Записать в result выбранный поток и его audit-metadata.

    При ``stream is None`` (исчерпание/ошибка API) поля предыдущего выбора
    обязательно удаляются: иначе на повторном dispatch в result остались бы
    stale ``review_stream_assumed_busy``/``review_stream_fallbacks``.
    """
    result["review_stream"] = stream
    if stream is not None:
        result["review_stream_assumed_busy"] = busy
        result["review_stream_fallbacks"] = fallbacks
    else:
        result.pop("review_stream_assumed_busy", None)
        result.pop("review_stream_fallbacks", None)


# --------------------------------------------------------------------- merge
def merge_manual_dev_pr(
    gh: Any,
    policy: ChannelPolicy,
    expected_head_sha: str,
    *,
    reviewer_app_id: int,
    manage_app_id: int,
    pause_value: str | None,
    review_wait_seconds: float = DEFAULT_REVIEW_WAIT_SECONDS,
    poll_interval: float = DEFAULT_POLL_SECONDS,
    lane: str = "",
    policy_ref: str = DEFAULT_POLICY_REF,
    policy_ref_sha: str | None = None,
    result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Выполнить полный fail-closed manual-channel merge.

    ``policy_ref``/``policy_ref_sha``: policy уже разрешена по exact SHA и
    сверена с main в :func:`resolve_channel_policy` до вызова.  Для
    ``policy_ref != main`` SHA обязан совпадать с head PR -- и на первом
    снимке, и повторно по свежему git/ref перед merge: policy, прочитанная с
    другого коммита, не может авторизовать merge (TOCTOU).

    ``result``: необязательный внешний dict (artifact-контекст main'а).
    Функция пишет в него по ходу гейтов, поэтому даже при исключении в нём
    остаются validated head/repo/pr, pause, files, native и review -- из них
    строится merge-failure signal.  Без аргумента создаётся новый dict.
    """
    # Lane проверяется ДО любых GitHub-вызовов и мутаций: чужая полоса
    # означала бы параллельный merge того же repository.
    lane = validate_lane(lane, policy)
    if not policy.enabled:
        raise ManualDevMergeError(
            f"channel {policy.channel_id!r} disabled — merge запрещён"
        )
    if reviewer_app_id <= 0 or manage_app_id <= 0:
        raise ManualDevMergeError(
            "reviewer/manage App IDs обязательны и должны быть положительными"
        )
    if reviewer_app_id == manage_app_id:
        raise ManualDevMergeError(
            "REVIEWER_APP_ID не должен совпадать с MANAGE_APP_ID"
        )

    if result is None:
        result = {}
    result.update(
        {
            "mode": "manual-dev-merge",
            "channel_id": policy.channel_id,
            "repo": policy.repository,
            "pr": policy.pr,
            "lane": lane,
            "policy_ref": normalize_policy_ref(policy_ref),
            "policy_ref_sha": policy_ref_sha,
            "expected_head_sha": expected_head_sha,
            "merged": False,
            "paused": False,
        }
    )

    # Per-attempt бюджет ожидания review ограничен сверху: workflow может
    # передать большее значение, но два повтора по 25 минут не оставляли
    # резерва публикации.  Ужатие видимо в результате, не тихое.
    requested_review_wait = float(review_wait_seconds)
    if requested_review_wait != requested_review_wait:  # NaN
        # NaN нельзя тихо превращать в 0: это скрыло бы сломанный вход.
        raise ManualDevMergeError(
            "review_wait_seconds: NaN недопустим (нужно конечное число секунд)"
        )
    review_wait_seconds = min(
        max(0.0, requested_review_wait), MAX_REVIEW_WAIT_SECONDS
    )
    result["review_wait_seconds"] = review_wait_seconds
    if review_wait_seconds != requested_review_wait:
        result["review_wait_clamped_from"] = requested_review_wait
        print(
            f"manual_dev_merge: ожидание review {requested_review_wait:g}s "
            f"ужато до {review_wait_seconds:g}s (MAX_REVIEW_WAIT_SECONDS)",
            file=sys.stderr,
        )

    # Initial scope/snapshot.  `blocked` is expected here because the fresh
    # meta-review has not been dispatched yet; it never permits merge by itself.
    pr = _get_pr_settled(gh, policy, result, context="первый снимок PR")
    try:
        head_sha, base_sha = validate_pr(
            pr, policy, expected_head_sha, allow_blocked=True
        )
    except StaleHeadError as exc:
        _mark_stale_head(result, exc)
        raise
    # policy_ref прочитан по exact SHA ветки: если он не равен head PR, policy
    # относится к другому коммиту (force-push между чтением policy и проверкой
    # PR) -- merge под чужой policy запрещён до dispatch/review.
    validate_policy_ref_pin(
        policy_ref, policy_ref_sha, head_sha, context="первый снимок PR"
    )
    validate_pr_context(pr, policy)
    result["head_sha"] = head_sha
    result["base_sha"] = base_sha
    result["base_ref"] = policy.base_ref
    result["head_ref"] = policy.head_ref
    # Defense-in-depth: PR с unconfirmed-лейблом не мержится и не получает
    # meta-review dispatch, пока лейбл не снят (train обычно скипает раньше).
    require_pr_not_unconfirmed(pr, label=pr_unconfirmed_label())

    paused, pause_source = pause_state(
        gh, policy, explicit_value=pause_value
    )
    result["pause_source"] = pause_source
    result["paused"] = paused
    if paused:
        raise ManualDevMergeError(f"pause включён: {pause_source}")

    entries = get_pr_files(gh, policy, pr)
    names = check_file_entries(entries, gh=gh, policy=policy, head_sha=head_sha)
    immune_paths = check_path_policy(names, policy)
    immune_touch = bool(immune_paths)
    if immune_touch:
        result["immune_touch"] = True
        result["immune_paths"] = immune_paths
    result["files"] = names

    native = native_check_verdict(
        gh,
        policy,
        head_sha,
        reviewer_app_id=reviewer_app_id,
        manage_app_id=manage_app_id,
    )
    result["native_checks"] = native

    # Baseline IDs make an old successful verdict unusable.
    baseline_runs = list_check_runs(
        gh, policy.repository, head_sha, REVIEW_CHECK_NAME
    )
    baseline_ids = {
        _run_id(run)
        for run in baseline_runs
        if str(run.get("head_sha") or "") == head_sha
    }
    result["baseline_review_ids"] = sorted(baseline_ids)

    # Cached reject: последний reviewer run на exact SHA уже completed
    # failure без unavailable-признака.  GitHub check run — единственный
    # «кеш» между запусками, отдельное состояние не вводится: повторный
    # dispatch того же SHA reject не изменит, поэтому честно отказываем
    # без dispatch и называем check id/url в reason.
    existing_reviewer_runs = review_runs_for_sha(
        baseline_runs, head_sha, reviewer_app_id, set()
    )
    if existing_reviewer_runs:
        cached_latest = max(existing_reviewer_runs, key=_run_id)
        if _review_is_reject(cached_latest):
            cached_reason = (
                "cached meta-review reject на exact SHA: "
                + _review_run_ref(cached_latest)
                + " — новый dispatch не выполняется; нужен новый SHA "
                "после исправления причин reject"
            )
            result["review"] = cached_reason
            _record_review_run(result, cached_latest)
            maybe_emit_review_fix_spec(
                gh,
                policy,
                head_sha,
                cached_latest,
                result,
                reviewer_app_id=reviewer_app_id,
                base_sha=base_sha,
            )
            raise _reject_error(cached_reason, result.get("review_fix_spec"))

    # PR-M2 reuse: meta-review success на exact head, привязанный к тому же
    # base SHA, переиспользуется без нового dispatch -- поток ревью не
    # расходуется (в том числе когда все потоки заняты).  Baseline-правило
    # ниже сохраняется: старый success без Base/с другим base не evidence.
    reused_review, reuse_reason = _review_reuse_candidate(
        baseline_runs, head_sha, reviewer_app_id, base_sha
    )
    result["review_reuse_reason"] = reuse_reason
    if reused_review is not None:
        result["review_reused"] = True
        result["review_reused_run_id"] = _run_id(reused_review)
        result["review_reused_base_sha"] = base_sha
        result["meta_review_dispatched"] = False
        result["meta_review_dispatch_count"] = 0
        result["review"] = (
            "reuse meta-review success на exact SHA с тем же base SHA: "
            + _review_run_ref(reused_review)
            + " (новый dispatch/поток не нужен)"
        )
        _record_review_class(result, reused_review, ok=True)
        _record_review_run(result, reused_review)
        # Reused run больше не baseline: финальный TOCTOU-pass обязан
        # перепроверить его тем же контрактом review_verdict.
        baseline_ids.discard(_run_id(reused_review))
        ok, review_run = True, reused_review
    else:
        # Выбор потока ревью (схема владельца 2026-12-17): свободный поток с
        # наименьшим номером по live active meta-review runs. Сбой API —
        # dispatch без stream-полей (ревьюер выберет поток сам); на cached
        # reject/unavailable семантику и последовательность dispatch'es это
        # не влияет.
        stream, busy_streams, fallback_streams = select_review_stream(
            gh, VERIFY_REPO
        )
        _record_review_stream(result, stream, busy_streams, fallback_streams)
        dispatch_meta_review(
            gh,
            policy,
            head_sha,
            stream=stream,
            assumed_busy=busy_streams,
            fallback_streams=fallback_streams,
        )
        result["meta_review_dispatched"] = True
        result["meta_review_dispatch_count"] = 1

        ok, reason, review_run = wait_for_fresh_review(
            gh,
            policy,
            head_sha,
            reviewer_app_id=reviewer_app_id,
            baseline_ids=baseline_ids,
            timeout=review_wait_seconds,
            poll=poll_interval,
        )
        result["review"] = reason
        _record_review_class(result, review_run, ok=ok)
        retry_class = None if ok else _review_retry_class(review_run)
        if retry_class is not None:
            # Ровно один повтор на merge-запуск: stale (вердикт относится к
            # другому head) и unavailable.  Первый run уходит в baseline, иначе
            # ожидание ниже снова увидело бы именно его как latest candidate.
            first_run = review_run
            result[f"review_{retry_class}_run_id"] = _run_id(first_run)
            result["review_retry_count"] = 1
            if retry_class == "stale":
                # Если PR уже на другом head, повтор на этом SHA бессмысленен:
                # нужен новый merge-запуск на новом head, а не второй dispatch.
                current_pr = _get_pr_settled(
                    gh, policy, result, context="stale review retry"
                )
                current_head = str((current_pr.get("head") or {}).get("sha") or "")
                if current_head != head_sha:
                    result["review_head_changed"] = {
                        "expected": head_sha,
                        "actual": current_head,
                    }
                    raise ManualDevMergeError(
                        f"meta-review stale: head изменился во время review "
                        f"({head_sha} -> {current_head or 'missing'}); вердикт не "
                        "относится к текущему head -- нужен новый merge-запуск на "
                        "новом head (retryable)"
                    )
            baseline_ids = set(baseline_ids)
            baseline_ids.add(_run_id(first_run))
            # Повторный dispatch — с тем же правилом выбора потока: свободный
            # с наименьшим номером по свежему списку (к моменту stale/unavailable
            # занятость потоков могла измениться).
            retry_stream, retry_busy, retry_fallbacks = select_review_stream(
                gh, VERIFY_REPO
            )
            _record_review_stream(
                result, retry_stream, retry_busy, retry_fallbacks
            )
            dispatch_meta_review(
                gh,
                policy,
                head_sha,
                stream=retry_stream,
                assumed_busy=retry_busy,
                fallback_streams=retry_fallbacks,
            )
            result["meta_review_dispatch_count"] = 2
            ok, reason, review_run = wait_for_fresh_review(
                gh,
                policy,
                head_sha,
                reviewer_app_id=reviewer_app_id,
                baseline_ids=baseline_ids,
                timeout=review_wait_seconds,
                poll=poll_interval,
            )
            result["review"] = reason
            final_retry_class = None if ok else _review_retry_class(review_run)
            _record_review_class(result, review_run, ok=ok)
            if final_retry_class is not None:
                _record_review_run(result, review_run)
                raise ManualDevMergeError(
                    reason
                    + f"; meta-review {final_retry_class} после единственного повтора "
                    f"(первый {_review_run_ref(first_run)}; "
                    f"повтор {_review_run_ref(review_run)}); merge запрещён"
                )
    if not ok:
        _record_review_run(result, review_run)
        maybe_emit_review_fix_spec(
            gh,
            policy,
            head_sha,
            review_run,
            result,
            reviewer_app_id=reviewer_app_id,
            base_sha=base_sha,
        )
        # Reject по содержанию несёт review-fix spec; таймаут, pending или
        # сбой workflow -- инфраструктурный сигнал, а не content reject.
        if _is_content_reject_run(review_run):
            raise _reject_error(reason, result.get("review_fix_spec"))
        raise ManualDevMergeError(reason)
    _record_review_run(result, review_run)
    if immune_touch:
        # Immune-touching PR: meta-review success обязан нести approve
        # Harness²-панели на exact head; иначе deferral (retryable), не merge.
        _require_immune_panel_approval(
            review_run,
            head_sha=head_sha,
            reviewer_app_id=reviewer_app_id,
            result=result,
            context="fresh review",
        )

    # TOCTOU pass: re-read every mutable gate immediately before merge.
    final_pr = _get_pr_settled(gh, policy, result, context="TOCTOU перед merge")
    try:
        final_sha, final_base_sha = validate_pr(final_pr, policy, expected_head_sha)
    except StaleHeadError as exc:
        _mark_stale_head(result, exc)
        raise
    validate_pr_context(final_pr, policy)
    if final_sha != head_sha:
        result["review_class"] = "stale"
        raise ManualDevMergeError("head SHA изменился во время review")
    if final_base_sha != base_sha:
        raise ManualDevMergeError("base SHA изменился во время review")
    final_entries = get_pr_files(gh, policy, final_pr)
    final_names = check_file_entries(
        final_entries, gh=gh, policy=policy, head_sha=final_sha
    )
    final_immune_paths = check_path_policy(final_names, policy)
    if bool(final_immune_paths) != immune_touch:
        raise ManualDevMergeError(
            "immune-состав PR изменился во время review -- merge отложен (retryable)"
        )
    if final_names != names:
        raise ManualDevMergeError("состав/paths PR изменились во время review")
    result["files"] = final_names

    paused_final, pause_source_final = pause_state(
        gh, policy, explicit_value=pause_value
    )
    result["pause_source"] = pause_source_final
    result["paused"] = paused_final
    if paused_final:
        raise ManualDevMergeError(
            f"pause включился перед merge: {pause_source_final}"
        )

    native_final = native_check_verdict(
        gh,
        policy,
        final_sha,
        reviewer_app_id=reviewer_app_id,
        manage_app_id=manage_app_id,
    )
    result["native_checks"] = native_final

    final_runs = list_check_runs(
        gh, policy.repository, final_sha, REVIEW_CHECK_NAME
    )
    review_ok, review_reason, final_review = review_verdict(
        final_runs, final_sha, reviewer_app_id, baseline_ids
    )
    result["review"] = review_reason
    _record_review_class(result, final_review, ok=review_ok)
    if not review_ok:
        _record_review_run(result, final_review)
        maybe_emit_review_fix_spec(
            gh,
            policy,
            final_sha,
            final_review,
            result,
            reviewer_app_id=reviewer_app_id,
            base_sha=final_base_sha,
        )
        if _is_content_reject_run(final_review):
            raise _reject_error(
                f"fresh meta-review перестал быть валидным перед merge: {review_reason}",
                result.get("review_fix_spec"),
            )
        raise ManualDevMergeError(
            f"fresh meta-review перестал быть валидным перед merge: {review_reason}"
        )
    _record_review_run(result, final_review)
    if immune_touch:
        # TOCTOU: панель обязана подтвердить approve на финальном exact head.
        _require_immune_panel_approval(
            final_review,
            head_sha=final_sha,
            reviewer_app_id=reviewer_app_id,
            result=result,
            context="TOCTOU перед merge",
        )

    # TOCTOU: policy-ветка читалась по exact SHA, но могла сдвинуться после
    # этого чтения.  Непосредственно перед merge перечитываем git/ref и
    # требуем, чтобы он всё ещё указывал на head PR, который будет смержен.
    policy_ref_name = normalize_policy_ref(policy_ref)
    if policy_ref_name != DEFAULT_POLICY_REF:
        recheck_sha = resolve_policy_ref_sha(gh, policy_ref_name)
        result["policy_ref_sha_recheck"] = recheck_sha
        validate_policy_ref_pin(
            policy_ref_name, recheck_sha, head_sha, context="перед merge"
        )

    # Review-fix ledger-гейт (TOCTOU, defence in depth): train уже проверял
    # ledger, но между тиком и PUT мог стартовать review-fix прогон на этом
    # head (гонка 26.12: смерженный PR убил 26-минутный прогон). Повторная
    # проверка непосредственно перед merge; активный прогон -- retryable-
    # отказ БЕЗ review_fix_spec/content_reject: spec на reject уже не
    # собрать, сигнал нужен только train'у для повтора.
    ledger_recheck = mt_review_fix_ledger_state(gh, policy, head_sha)
    if ledger_recheck["active"]:
        raise ManualDevMergeError(
            f"review-fix прогон стартовал во время review: "
            f"{ledger_recheck['reason']} -- merge отложен (retryable)"
        )
    # TOCTOU: лейбл мог появиться между первым снимком и PUT merge.
    require_pr_not_unconfirmed(final_pr, label=pr_unconfirmed_label())

    payload = {
        "sha": expected_head_sha,
        "merge_method": "squash",
        "commit_title": f"Merge {policy.channel_id} PR #{policy.pr}",
        "commit_message": (
            f"Trusted manual-channel merge: {policy.channel_id}\n"
            f"PR: {policy.repository}#{policy.pr}\n"
            f"Head SHA: {expected_head_sha}"
        ),
    }
    try:
        result["merge_attempted"] = True
        data = gh.put(
            f"/repos/{policy.repository}/pulls/{policy.pr}/merge", payload
        ) or {}
    except GitHubError as exc:
        raise ManualDevMergeError(
            f"GitHub merge отклонил PR ({exc.status}): {exc.body[:300]}"
        ) from exc
    if not isinstance(data, dict):
        raise ManualDevMergeError("GitHub вернул неожиданный payload merge")
    result["merged"] = bool(data.get("merged"))
    result["merge_sha"] = data.get("sha")
    result["merge_message"] = data.get("message")
    if not result["merged"]:
        raise ManualDevMergeError(
            f"GitHub не слил PR: {data.get('message') or 'unknown reason'}"
        )
    result["reason"] = "manual-channel PR merged after all fail-closed gates"
    return result


# ----------------------------------------------------------------------- main
def _parse_app_id(raw: str | None, *, flag: str) -> int:
    text = str(raw or "").strip()
    if not text:
        raise ManualDevMergeError(f"{flag} обязателен")
    try:
        value = int(text, 10)
    except ValueError as exc:
        raise ManualDevMergeError(f"{flag}: не число: {raw!r}") from exc
    if value <= 0:
        raise ManualDevMergeError(f"{flag}: должен быть положительным App ID")
    return value


def _write_result(path: str, result: dict[str, Any]) -> None:
    if not path:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--channel-id", required=True, help="id из frozen policy")
    parser.add_argument(
        "--expected-head-sha", required=True, help="exact 40-char head SHA PR"
    )
    parser.add_argument("--manifest", default=str(DEFAULT_MANIFEST))
    parser.add_argument(
        "--policy-ref",
        default=DEFAULT_POLICY_REF,
        help=(
            "branch ref, откуда ЧИТАЕТСЯ manual-dev-channels.yml как данные "
            f"(default {DEFAULT_POLICY_REF}); workflow всегда исполняется из main"
        ),
    )
    parser.add_argument(
        "--reviewer-app-id", default="", help="числовой ID App независимого reviewer"
    )
    parser.add_argument(
        "--manage-app-id", default="", help="числовой ID App доверенного merger"
    )
    parser.add_argument(
        "--pause-value",
        default=None,
        help=f"trusted repo variable {PAUSE_VARIABLE} (true/false)",
    )
    parser.add_argument(
        "--review-wait-seconds",
        type=float,
        default=DEFAULT_REVIEW_WAIT_SECONDS,
    )
    parser.add_argument("--poll-interval", type=float, default=DEFAULT_POLL_SECONDS)
    parser.add_argument(
        "--lane",
        default="",
        help="полоса merger'а: канонический owner/repo канала (обязателен)",
    )
    parser.add_argument("--out", default="", help="JSON result path")
    args = parser.parse_args(argv)

    result: dict[str, Any] = {
        "mode": "manual-dev-merge",
        "channel_id": args.channel_id,
        "lane": args.lane,
        "expected_head_sha": args.expected_head_sha,
        "merged": False,
        "paused": False,
    }
    # Клиент может не создаться (нет GH_TOKEN): signal-путь обязан работать
    # и в этом случае, сканируя только env-секреты.
    gh: Any = None
    try:
        policy_ref = normalize_policy_ref(args.policy_ref)
        result["policy_ref"] = policy_ref
        token = os.environ.get("GH_TOKEN", "").strip()
        if not token:
            raise ManualDevMergeError("GH_TOKEN не задан")
        gh = GitHub(token=token)
        # Локальный checkout -- всегда main (workflow диспатчится ref=main).
        # Ветка policy_ref читается только как данные и сверяется с main.
        policies = load_policy(Path(args.manifest))
        # policy_ref резолвится в exact SHA ДО policy-валидации: SHA фиксируется
        # в структурированном результате (аудит), даже если сверка policy затем
        # отклонит запуск.  Один git/ref GET на запуск.
        resolved_policy_sha: str | None = None
        if policy_ref != DEFAULT_POLICY_REF:
            resolved_policy_sha = resolve_policy_ref_sha(gh, policy_ref)
            result["policy_ref_sha"] = resolved_policy_sha
        policy, policy_ref_sha = resolve_channel_policy(
            gh,
            policies,
            args.channel_id,
            policy_ref,
            policy_ref_sha=resolved_policy_sha,
        )
        result.update(
            {
                "repo": policy.repository,
                "pr": policy.pr,
                "head_sha": args.expected_head_sha
                if SHA_RE.fullmatch(args.expected_head_sha)
                else "",
            }
        )
        reviewer_app_id = _parse_app_id(
            args.reviewer_app_id, flag="--reviewer-app-id"
        )
        manage_app_id = _parse_app_id(args.manage_app_id, flag="--manage-app-id")
        if reviewer_app_id == manage_app_id:
            raise ManualDevMergeError(
                "--reviewer-app-id совпадает с --manage-app-id"
            )
        # result передаётся в merge: на сбое в нём остаются пройденные гейты
        # (head/pause/files/native/review), из которых строится сигнал.
        result = merge_manual_dev_pr(
            gh,
            policy,
            args.expected_head_sha,
            reviewer_app_id=reviewer_app_id,
            manage_app_id=manage_app_id,
            pause_value=args.pause_value,
            review_wait_seconds=args.review_wait_seconds,
            poll_interval=args.poll_interval,
            lane=args.lane,
            policy_ref=policy_ref,
            policy_ref_sha=policy_ref_sha,
            result=result,
        )
    except ManualDevMergeError as exc:
        result["merged"] = False
        result["reason"] = str(exc)
        if getattr(exc, "deferred", False):
            result["deferred"] = True
        # Спека собрана в merge-функции, чей локальный result потерян из-за
        # исключения: переносим её в итоговый artifact.
        if exc.review_fix_spec is not None:
            result["review_fix_spec"] = exc.review_fix_spec
        # Content reject уже несёт review-fix spec; для остальных сбоев --
        # структурированный сигнал (issue не создаётся и не мутируется).
        attach_merge_failure_signal(result, exc, gh=gh)
        print(f"manual_dev_merge: {exc}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 — unexpected error is also fail-closed
        result["merged"] = False
        result["reason"] = f"{type(exc).__name__}: {str(exc)[:400]}"
        attach_merge_failure_signal(result, exc, gh=gh)
        print(f"manual_dev_merge: ошибка: {result['reason']}", file=sys.stderr)

    # T127: форвард сигнала в fah-core ДО фиксации артефакта. Сбой отправки
    # не меняет exit code, но обязан попасть в result (error_class=retryable),
    # иначе train по записи «merger уже диспатчился» не повторит review-fix.
    try:
        forward_failure_events(gh, result)
    except Exception as exc:  # noqa: BLE001 - артефакт важнее форварда
        _record_forward_failure(result, "forward")
        print(
            f"manual_dev_merge: forward упал неожиданно: {type(exc).__name__}",
            file=sys.stderr,
        )
    _write_result(args.out, result)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("merged") else 1


if __name__ == "__main__":
    raise SystemExit(main())
