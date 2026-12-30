#!/usr/bin/env python3
"""Decision-слой харнеса: типизированные решения на NVIDIA Nemotron.

Модель отвечает только на объявленные вопросы (``noul``/``choice``/``score``)
и возвращает вероятности, а не свободный текст. Клиент нужен там, где харнесу
требуется дискретный выбор: приоритизация готовых PR в merge-train, triage
issue, классификация producer-сбоя. Решение остаётся за кодом: модель даёт
суждение, пороги и действия определяет вызывающий.

Единственный upstream-протокол -- OpenAI-совместимый NVIDIA chat-completions
(``POST {base_url}/chat/completions``); ответ модели -- строгий JSON
``{"answers": {<name>: <answer>}}``, который валидируется до возврата.

Конфиг декларативный, секретов в файле нет::

    models:
      snap:
        provider: nvidia
        base_url: https://integrate.api.nvidia.com/v1
        key_env: NVIDIA_API_KEY   # ИМЯ переменной окружения, а не ключ
        model: nvidia/nemotron-3-ultra-550b-a55b
        timeout: 60
        queue: service

Если ``fah.config.yml`` нет (или в нём нет нужного alias), действуют
env-переменные ``HARNESS_DECISION_BASE_URL``, ``HARNESS_DECISION_MODEL``,
``HARNESS_DECISION_TIMEOUT`` и документированные дефолты. Значение ключа
никогда не логируется и не попадает в текст исключений.

Ретраи: только ``429``/``5xx`` с ``Retry-After`` или backoff в пределах общего
``timeout``; прочие ``4xx`` не лечатся повтором.

Политика хранения: клиент не отправляет провайдеру флаг сохранения (``store``
не входит в контракт NVIDIA chat-completions), ответ валидируется и
возвращается вызывающему; сам харнес решений не хранит. ``finish_reason:
length`` -- явная ошибка: обрезанный JSON не принимается.
"""
from __future__ import annotations

import errno
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
CONFIG_PATH = ROOT / "fah.config.yml"

DEFAULT_ALIAS = "snap"
DEFAULT_PROVIDER = "nvidia"
DEFAULT_BASE_URL = "https://integrate.api.nvidia.com/v1"
DEFAULT_KEY_ENV = "NVIDIA_API_KEY"
# Тот же единственный NVIDIA model id, что в каноне NEMOTRON_ALL_NVIDIA:
# конкретную модель переопределяет конфиг/env, дефолт здесь один.
DEFAULT_MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
DEFAULT_TIMEOUT = 60.0

BASE_URL_ENV = "HARNESS_DECISION_BASE_URL"
MODEL_ENV = "HARNESS_DECISION_MODEL"
TIMEOUT_ENV = "HARNESS_DECISION_TIMEOUT"

# Старые SubQ-имена остаются deprecated-fallback'ом (новое имя приоритетнее),
# чтобы операторский env не ломался молча; каждое имя предупреждает один раз.
_DEPRECATED_ENV = {
    "SUBQ_BASE_URL": BASE_URL_ENV,
    "SUBQ_SNAP_MODEL": MODEL_ENV,
    "SUBQ_SNAP_TIMEOUT": TIMEOUT_ENV,
}
_WARNED_ENV: set[str] = set()

CHAT_COMPLETIONS_PATH = "chat/completions"
# 8192 токенов хватает типичному батчу вопросов; при MAX_QUESTIONS ответ
# может не поместиться, поэтому finish_reason=length -- явная ошибка, а не
# молча обрезанный JSON.
MAX_OUTPUT_TOKENS = 8192

MAX_QUESTIONS = 256
MAX_NAME_LENGTH = 100
MIN_CHOICE_OPTIONS = 2
MAX_CHOICE_OPTIONS = 2500
MIN_SCORE_LEVELS = 2
MAX_SCORE_LEVELS = 10

# Ретраи: только 429 и 5xx, не больше MAX_ATTEMPTS попыток и общего timeout.
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = (1.0, 2.0)
MAX_RETRY_AFTER = 60.0
PROBABILITY_TOLERANCE = 0.01
# Ответ провайдера (JSON chat-completions) ограничен по размеру до json.loads;
# лимит переиспользует harness_config.MAX_FILE_BYTES (256 КиБ).
import harness_config as hc  # noqa: E402

MAX_RESPONSE_BYTES = hc.MAX_FILE_BYTES

QUESTION_TYPES = frozenset({"noul", "choice", "score"})
_QUESTION_FIELDS = frozenset({"name", "type", "instructions", "criteria"})
_RESPONSE_FIELDS = frozenset({"model", "answers", "usage"})
_ANSWER_FIELDS = {
    "noul": frozenset({"type", "noul"}),
    "choice": frozenset({"type", "choice", "probabilities", "confidence"}),
    "score": frozenset({"type", "score", "legend", "probabilities", "confidence"}),
}

SYSTEM_PROMPT = (
    "Ты decision-слой харнеса: отвечаешь только на объявленные вопросы и "
    "возвращаешь строгий JSON.\n"
    "Верни ОДИН JSON-объект вида {\"answers\": {<имя вопроса>: <ответ>}} и "
    "ничего больше: без markdown, без пояснений и текста вокруг.\n"
    "Формат ответа по типу вопроса:\n"
    "- noul: {\"type\": \"noul\", \"noul\": <вероятность 0..1>}\n"
    "- choice: {\"type\": \"choice\", \"choice\": <одна из options>, "
    "\"probabilities\": {<option>: <вероятность>, ...}, \"confidence\": <0..1>}\n"
    "- score: {\"type\": \"score\", \"score\": <число в диапазоне уровней>, "
    "\"legend\": {<уровень>: <подпись>, ...}, "
    "\"probabilities\": {<уровень>: <вероятность>, ...}, \"confidence\": <0..1>}\n"
    "Для choice probabilities покрывают ровно все options, для score -- ровно "
    "все уровни; сумма вероятностей каждого вопроса равна 1.\n"
    "Не добавляй вопросы или имена, которых нет в запросе. Не повторяй "
    "секреты из state."
)


class DecisionModelError(RuntimeError):
    """Ошибка decision-клиента; текст безопасен (без ключей и токенов)."""


# ------------------------------------------------------------------- helpers
def _sleep(seconds: float) -> None:
    """Точка подмены в тестах: реальный sleep не нужен unit-тестам."""
    time.sleep(max(0.0, float(seconds)))


def _redact(text: str, secret: str) -> str:
    """Вырезать значение ключа из любого текста, уходящего в исключение."""
    out = str(text)
    if secret and len(secret) >= 4:
        out = out.replace(secret, "***")
    return out


def _number(value: Any) -> float | None:
    """Число из JSON или числовой env-строки; None для мусора, bool и NaN/inf.

    Env-переменные всегда приходят строками (``HARNESS_DECISION_TIMEOUT=60``),
    поэтому числовая строка после strip парсится как int/float. Знак и ноль
    здесь не отвергаются: диапазон проверяет вызывающий (вероятности 0..1,
    score 0..levels-1, timeout > 0).
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _require_probability(value: Any, label: str) -> float:
    number = _number(value)
    if number is None or not 0.0 <= number <= 1.0:
        raise DecisionModelError(f"{label} must be a number within 0..1")
    return number


# -------------------------------------------------------------------- config
def _read_config_text(path: Path, max_bytes: int = hc.MAX_FILE_BYTES) -> str:
    """Прочитать fah.config.yml с лимитом байт (symlink-follow допустим)."""
    with path.open("rb") as fh:
        raw = fh.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise OSError(
            errno.EFBIG,
            f"config too large (> {max_bytes} bytes; fail-closed): {path}",
        )
    return raw.decode("utf-8")


def _load_models() -> dict[str, Any]:
    """Блок ``models`` из fah.config.yml; пустой dict, если файла нет."""
    path = CONFIG_PATH
    if not path.exists():
        return {}
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - PyYAML в requirements
        raise DecisionModelError(
            "PyYAML is required to read fah.config.yml"
        ) from exc
    try:
        data = yaml.safe_load(_read_config_text(path, hc.MAX_FILE_BYTES)) or {}
    except OSError as exc:
        raise DecisionModelError(f"cannot read fah.config.yml: {exc}") from exc
    except yaml.YAMLError as exc:
        raise DecisionModelError(f"invalid YAML in fah.config.yml: {exc}") from exc
    if not isinstance(data, dict):
        raise DecisionModelError("fah.config.yml must be a mapping")
    models = data.get("models") or {}
    if not isinstance(models, dict):
        raise DecisionModelError("fah.config.yml: models must be a mapping")
    return models


def _alias_entry(alias: str) -> dict[str, Any]:
    models = _load_models()
    entry = models.get(alias)
    if entry is None:
        return {}
    if not isinstance(entry, dict):
        raise DecisionModelError(f"fah.config.yml: models.{alias} must be a mapping")
    return entry


def _deprecated_env(name: str) -> str | None:
    """Старое SUBQ_* env-значение с одноразовым warning; None, если пусто.

    Новое ``HARNESS_DECISION_*`` имя всегда приоритетнее старого. Значение
    возвращается только вызывающему и никогда не печатается.
    """
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return None
    replacement = _DEPRECATED_ENV[name]
    if name not in _WARNED_ENV:
        _WARNED_ENV.add(name)
        print(
            f"decision_model: {name} is deprecated; use {replacement}",
            file=sys.stderr,
        )
    return str(raw)


def resolve_config(alias: str = DEFAULT_ALIAS) -> dict[str, Any]:
    """Несекретная конфигурация alias'а: config-файл, затем env, затем дефолты.

    Ключ сюда не входит: его читает :func:`decide` по ``key_env`` и только
    на момент запроса, поэтому конфиг можно безопасно печатать/логировать.
    """
    entry = _alias_entry(alias)
    provider = str(entry.get("provider") or DEFAULT_PROVIDER).strip()
    if provider != DEFAULT_PROVIDER:
        raise DecisionModelError(
            f"models.{alias}: unsupported provider {provider!r} "
            f"(decision client speaks {DEFAULT_PROVIDER!r} chat-completions)"
        )
    base_url = str(
        entry.get("base_url")
        or os.environ.get(BASE_URL_ENV)
        or _deprecated_env("SUBQ_BASE_URL")
        or DEFAULT_BASE_URL
    ).strip().rstrip("/")
    if not base_url.startswith(("http://", "https://")):
        raise DecisionModelError(f"models.{alias}: base_url must be an http(s) URL")
    key_env = str(entry.get("key_env") or DEFAULT_KEY_ENV).strip()
    if not key_env:
        raise DecisionModelError(f"models.{alias}: key_env must name an env variable")
    model = str(
        entry.get("model")
        or os.environ.get(MODEL_ENV)
        or _deprecated_env("SUBQ_SNAP_MODEL")
        or DEFAULT_MODEL
    ).strip()
    if not model:
        raise DecisionModelError(f"models.{alias}: model must not be empty")
    raw_timeout = (
        entry.get("timeout")
        or os.environ.get(TIMEOUT_ENV)
        or _deprecated_env("SUBQ_SNAP_TIMEOUT")
        or DEFAULT_TIMEOUT
    )
    timeout = _number(raw_timeout)
    if timeout is None or timeout <= 0:
        raise DecisionModelError(f"models.{alias}: timeout must be a positive number")
    return {
        "provider": provider,
        "base_url": base_url,
        "key_env": key_env,
        "model": model,
        "timeout": timeout,
        "queue": str(entry.get("queue") or "").strip(),
    }


def _api_key(key_env: str) -> str:
    key = str(os.environ.get(key_env) or "").strip()
    if not key:
        # Fail-closed ДО HTTP: имя переменной не секрет, значение не читаем.
        raise DecisionModelError(
            f"decision model key is not configured: env {key_env} is not set"
        )
    return key


# ---------------------------------------------------------------- validation
def _choice_values(criteria: Any) -> list[str]:
    """Имена опций choice (2..2500): строка или объект с name/value/label."""
    if not isinstance(criteria, list):
        raise DecisionModelError("choice criteria must be a list of options")
    if not MIN_CHOICE_OPTIONS <= len(criteria) <= MAX_CHOICE_OPTIONS:
        raise DecisionModelError(
            f"choice criteria must have {MIN_CHOICE_OPTIONS}..{MAX_CHOICE_OPTIONS} "
            f"options (got {len(criteria)})"
        )
    values: list[str] = []
    for index, option in enumerate(criteria):
        value = ""
        if isinstance(option, str):
            value = option.strip()
        elif isinstance(option, dict):
            for field in ("name", "value", "label", "option"):
                raw = option.get(field)
                if isinstance(raw, str) and raw.strip():
                    value = raw.strip()
                    break
        if not value:
            raise DecisionModelError(f"choice option {index} has no name")
        if value in values:
            raise DecisionModelError(f"choice option {index} duplicates {value!r}")
        values.append(value)
    return values


def _score_levels(criteria: Any) -> int:
    """Число уровней score (2..10); сами подписи уровней не интерпретируем."""
    if not isinstance(criteria, (list, dict)):
        raise DecisionModelError("score criteria must be a list or mapping of levels")
    levels = len(criteria)
    if not MIN_SCORE_LEVELS <= levels <= MAX_SCORE_LEVELS:
        raise DecisionModelError(
            f"score criteria must have {MIN_SCORE_LEVELS}..{MAX_SCORE_LEVELS} "
            f"levels (got {levels})"
        )
    return levels


def _validate_questions(questions: Any) -> list[dict[str, Any]]:
    if not isinstance(questions, list):
        raise DecisionModelError("questions must be a list")
    if not 1 <= len(questions) <= MAX_QUESTIONS:
        raise DecisionModelError(
            f"questions must have 1..{MAX_QUESTIONS} entries (got {len(questions)})"
        )
    validated: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(questions):
        if not isinstance(item, dict):
            raise DecisionModelError(f"question {index} must be an object")
        extra = set(item) - _QUESTION_FIELDS
        if extra:
            raise DecisionModelError(
                f"question {index} has unsupported fields: {sorted(extra)}"
            )
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            raise DecisionModelError(f"question {index} must have a non-empty name")
        name = name.strip()
        if len(name) > MAX_NAME_LENGTH:
            raise DecisionModelError(
                f"question {index} name is longer than {MAX_NAME_LENGTH} characters"
            )
        if name in seen:
            raise DecisionModelError(f"question name {name!r} is duplicated")
        seen.add(name)
        qtype = item.get("type")
        if qtype not in QUESTION_TYPES:
            raise DecisionModelError(
                f"question {name!r} type must be one of {sorted(QUESTION_TYPES)}"
            )
        question: dict[str, Any] = {"name": name, "type": qtype}
        instructions = item.get("instructions")
        if instructions is not None:
            if not isinstance(instructions, str):
                raise DecisionModelError(
                    f"question {name!r} instructions must be a string"
                )
            if instructions.strip():
                question["instructions"] = instructions
        criteria = item.get("criteria")
        if qtype == "noul":
            if criteria is not None:
                if not isinstance(criteria, dict):
                    raise DecisionModelError(
                        f"question {name!r} noul criteria must be an object"
                    )
                question["criteria"] = criteria
        elif qtype == "choice":
            _choice_values(criteria)
            question["criteria"] = criteria
        else:
            _score_levels(criteria)
            question["criteria"] = criteria
        validated.append(question)
    return validated


def _validate_state(state: Any) -> None:
    if not isinstance(state, (str, dict, list)):
        raise DecisionModelError("state must be text, an object or an array")
    try:
        json.dumps(state)
    except (TypeError, ValueError) as exc:
        raise DecisionModelError(f"state is not JSON-serializable: {exc}") from exc


# ------------------------------------------------------------------- HTTP
def _retry_after(exc: urllib.error.HTTPError) -> float | None:
    """Retry-After в секундах (число или HTTP-date); None, если заголовка нет."""
    headers = getattr(exc, "headers", None)
    raw = headers.get("Retry-After") if headers is not None else None
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        try:
            moment = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
        if moment is None:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        seconds = (moment - datetime.now(timezone.utc)).total_seconds()
    return min(max(seconds, 0.0), MAX_RETRY_AFTER)


def _http_error_detail(exc: urllib.error.HTTPError, key: str) -> str:
    """Короткий безопасный detail ошибки: error_type/message, без ключа."""
    try:
        raw = exc.read(MAX_RESPONSE_BYTES).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - тело ошибки не обязано читаться
        raw = ""
    detail = ""
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        data = None
    if isinstance(data, dict):
        inner = data.get("detail")
        if isinstance(inner, dict):
            error_type = str(inner.get("error_type") or "").strip()
            message = str(inner.get("message") or "").strip()
            detail = ": ".join(part for part in (error_type, message) if part)
        elif inner:
            detail = str(inner)
        if not detail and isinstance(data.get("error"), dict):
            error = data["error"]
            detail = str(error.get("message") or error.get("type") or "").strip()
    if not detail:
        detail = " ".join(raw.split())[:300]
    return _redact(detail, key) or "no detail"


def _post_json(
    url: str,
    payload: dict[str, Any],
    key: str,
    budget: float,
) -> dict[str, Any]:
    """POST с ограниченными ретраями 429/5xx в пределах общего budget."""
    try:
        body = json.dumps(payload).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise DecisionModelError(f"decision request is not JSON-serializable: {exc}") from exc
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "free-autonomy-harness",
    }
    deadline = time.monotonic() + float(budget)
    last_error: DecisionModelError | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=remaining) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            detail = _http_error_detail(exc, key)
            retryable = exc.code == 429 or 500 <= exc.code <= 599
            if not retryable:
                # 400/401/402/403/413/422 и прочие 4xx не лечатся повтором.
                raise DecisionModelError(f"decision API {exc.code}: {detail}") from exc
            last_error = DecisionModelError(f"decision API {exc.code}: {detail}")
            wait = _retry_after(exc)
            if wait is None:
                wait = BACKOFF_SECONDS[min(attempt - 1, len(BACKOFF_SECONDS) - 1)]
            if attempt >= MAX_ATTEMPTS or wait >= deadline - time.monotonic():
                raise last_error from exc
            _sleep(wait)
            continue
        except (urllib.error.URLError, TimeoutError) as exc:
            reason = _redact(str(getattr(exc, "reason", exc)), key)
            last_error = DecisionModelError(f"decision API unavailable: {reason}")
            backoff = BACKOFF_SECONDS[min(attempt - 1, len(BACKOFF_SECONDS) - 1)]
            if attempt >= MAX_ATTEMPTS or backoff >= deadline - time.monotonic():
                raise last_error from exc
            _sleep(backoff)
            continue
        if len(raw) > MAX_RESPONSE_BYTES:
            raise DecisionModelError(
                f"decision API response too large "
                f"(> {MAX_RESPONSE_BYTES} bytes; fail-closed)"
            )
        if not raw:
            raise DecisionModelError("decision API returned an empty body")
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise DecisionModelError(f"decision API returned invalid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise DecisionModelError("decision API returned a non-object payload")
        return data
    raise last_error or DecisionModelError(
        f"decision request timed out after {float(budget):g}s"
    )


# --------------------------------------------------------- request / response
def _request_body(
    config: dict[str, Any],
    state: Any,
    questions: list[dict[str, Any]],
) -> dict[str, Any]:
    """OpenAI-совместимое тело chat-completions с state и вопросами.

    ``store`` не отправляется: NVIDIA chat-completions не определяет этот
    флаг, а харнес не просит провайдера хранить решения.
    """
    user_content = json.dumps(
        {"state": state, "questions": questions},
        ensure_ascii=False,
        sort_keys=True,
    )
    return {
        "model": config["model"],
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        "temperature": 0,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "stream": False,
    }


def _strip_code_fence(text: str) -> str:
    """Снять markdown-ограждение вокруг JSON, если модель его добавила."""
    value = text.strip()
    if not value.startswith("```"):
        return value
    lines = value.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines).strip()


def _message_content(data: dict[str, Any]) -> str:
    """Текст ответа из chat-completions envelope; fail-closed на мусор."""
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise DecisionModelError("decision API returned no choices")
    first = choices[0]
    if isinstance(first, dict) and first.get("finish_reason") == "length":
        raise DecisionModelError(
            "decision answer was truncated (finish_reason=length); "
            "reduce the number of questions per request"
        )
    message = first.get("message") if isinstance(first, dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        raise DecisionModelError("decision API returned an empty answer")
    return _strip_code_fence(content)


def _parse_content(text: str) -> dict[str, Any]:
    """Строгий JSON-объект ответа модели; без свободного текста."""
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise DecisionModelError(f"decision answer is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise DecisionModelError("decision answer must be a JSON object")
    return data


# ------------------------------------------------------------------ answers
def _validate_probabilities(value: Any, name: str) -> dict[str, float]:
    if not isinstance(value, dict) or not value:
        raise DecisionModelError(f"answer {name!r} has no probabilities")
    out: dict[str, float] = {}
    for option, probability in value.items():
        if not isinstance(option, str) or not option:
            raise DecisionModelError(f"answer {name!r} has a non-string probability key")
        out[option] = _require_probability(
            probability, f"answer {name!r} probability {option!r}"
        )
    total = sum(out.values())
    if abs(total - 1.0) > PROBABILITY_TOLERANCE:
        raise DecisionModelError(
            f"answer {name!r} probabilities sum to {total:.3f}, expected ~1"
        )
    return out


def _sanitize_answer(name: str, question: dict[str, Any], answer: Any) -> dict[str, Any]:
    if not isinstance(answer, dict):
        raise DecisionModelError(f"answer {name!r} must be an object")
    qtype = question["type"]
    if answer.get("type") != qtype:
        raise DecisionModelError(
            f"answer {name!r} has type {answer.get('type')!r}, expected {qtype!r}"
        )
    extra = set(answer) - _ANSWER_FIELDS[qtype]
    if extra:
        raise DecisionModelError(f"answer {name!r} has unsupported fields: {sorted(extra)}")
    if qtype == "noul":
        return {
            "type": "noul",
            "noul": _require_probability(answer.get("noul"), f"answer {name!r} noul"),
        }
    probabilities = _validate_probabilities(answer.get("probabilities"), name)
    confidence = _require_probability(
        answer.get("confidence"), f"answer {name!r} confidence"
    )
    if qtype == "choice":
        options = _choice_values(question["criteria"])
        choice = answer.get("choice")
        if choice not in options:
            raise DecisionModelError(
                f"answer {name!r} choice {choice!r} is not one of the options"
            )
        if set(probabilities) != set(options):
            raise DecisionModelError(
                f"answer {name!r} probabilities must cover exactly the options"
            )
        return {
            "type": "choice",
            "choice": choice,
            "probabilities": probabilities,
            "confidence": confidence,
        }
    levels = _score_levels(question["criteria"])
    if len(probabilities) != levels:
        raise DecisionModelError(
            f"answer {name!r} probabilities must have one entry per level ({levels})"
        )
    score = _number(answer.get("score"))
    if score is None or not 0.0 <= score <= levels - 1:
        raise DecisionModelError(
            f"answer {name!r} score must be within 0..{levels - 1}"
        )
    legend = answer.get("legend")
    if legend is not None:
        if not isinstance(legend, dict) or not legend:
            raise DecisionModelError(f"answer {name!r} legend must be a non-empty object")
        if {str(key) for key in legend} != set(probabilities):
            raise DecisionModelError(
                f"answer {name!r} legend keys must match probabilities"
            )
        legend = {str(key): str(value) for key, value in legend.items()}
    return {
        "type": "score",
        "score": score,
        "legend": legend or {},
        "probabilities": probabilities,
        "confidence": confidence,
    }


def _sanitize_answers(
    data: dict[str, Any], questions: list[dict[str, Any]]
) -> dict[str, Any]:
    extra = set(data) - _RESPONSE_FIELDS
    if extra:
        raise DecisionModelError(
            f"decision answer has unexpected fields: {sorted(extra)}"
        )
    if "model" in data and not isinstance(data["model"], str):
        raise DecisionModelError("decision answer model must be a string")
    if "usage" in data and not isinstance(data["usage"], dict):
        raise DecisionModelError("decision answer usage must be an object")
    answers = data.get("answers")
    if not isinstance(answers, dict):
        raise DecisionModelError("decision answer has no answers object")
    expected = {question["name"]: question for question in questions}
    unknown = set(answers) - set(expected)
    if unknown:
        raise DecisionModelError(
            f"decision answer answers unknown questions: {sorted(unknown)}"
        )
    missing = set(expected) - set(answers)
    if missing:
        raise DecisionModelError(f"decision answer misses answers: {sorted(missing)}")
    return {
        name: _sanitize_answer(name, question, answers[name])
        for name, question in expected.items()
    }


# -------------------------------------------------------------------- public
def decide(
    state: Any,
    questions: list[dict[str, Any]],
    *,
    alias: str = DEFAULT_ALIAS,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Один decision-запрос к Nemotron → санитизированные answers.

    ``state`` -- текст, объект или массив (JSON); ``questions`` -- 1..256
    вопросов ``{"name", "type", "instructions"?, "criteria"?}``. Ошибка
    конфигурации/валидации/ответа поднимает :class:`DecisionModelError`;
    свободного текста модель не возвращает, и клиент его не принимает.
    """
    validated = _validate_questions(questions)
    _validate_state(state)
    config = resolve_config(alias)
    key = _api_key(config["key_env"])
    budget = config["timeout"] if timeout is None else _number(timeout)
    if budget is None or budget <= 0:
        raise DecisionModelError("timeout must be a positive number")
    payload = _request_body(config, state, validated)
    data = _post_json(
        f"{config['base_url']}/{CHAT_COMPLETIONS_PATH}", payload, key, budget
    )
    return _sanitize_answers(_parse_content(_message_content(data)), validated)
