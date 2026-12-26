#!/usr/bin/env python3
"""Snap-приоритизация готовых каналов merge-train -- отдельный decision-слой.

Merge-train последовательный: за прогон он будит ровно один merger, поэтому
порядок обхода готовых каналов решает, что смержится раньше. Детерминированный
порядок (channel_id) остаётся fallback'ом; decision-слой даёт мнение о приоритете,
а пороги и действия остаются за кодом.

Контракт::

    rank_ready(state, candidate_ids, decide_fn=None, *,
               expected_out=None) -> list[str] | None

* ``None`` -- Snap выключен/недоступен/ответ не прошёл пороги. Вызывающий
  (merge_train) обязан сохранить свой детерминированный порядок.
* список -- ТОЛЬКО перестановка ``candidate_ids``: множество на выходе равно
  входному, ничего не добавляется и не теряется.
* ``expected_out`` -- необязательный audit-словарь ``{channel_id: E}``: это
  не решение, а наблюдаемость для плана merge-train.

``state`` -- policy-метаданные каналов, БЕЗ SHA/title/body/токенов::

    {"<channel_id>": {"channel_id": ..., "repository": ..., "pr": ...,
                      "base_ref": ..., "head_ref": ..., "issue": ...,
                      "lane_remaining": ..., "files": [...]}}

Лишние поля отбрасываются по белому списку до отправки в Snap.

Вопросы Snap: по одному ``score`` на канал (``priority_<i>``), уровни
0 low / 1 normal / 2 urgent. Ожидаемая оценка ``E = sum(level * p_level)``;
порядок -- ``sort(-E, channel_id)``. Margin -- разрыв E между первым и вторым
кандидатом: слишком близкие оценки не дают права менять порядок.

Клиент decision-слоя загружается лениво из core-checkout
(``HARNESS_CORE_SCRIPTS`` или ``core-checkout/scripts``); модель и протокол
задаёт конфиг ЭТОГО клиента, а не ``HARNESS_DECISION_*`` manage-settings.
После перехода fah-core на Nemotron это Nemotron; пока core отдаёт legacy
SubQ-клиент, приоритизация честно отключается (warning в stderr, ``None``),
и merge-train сохраняет детерминированный порядок. Kill-switch:
``HARNESS_SNAP_DECISIONS=0``. Таймаут: ``SNAP_PRIORITY_TIMEOUT`` в секундах
(default 15).
"""
from __future__ import annotations

import importlib.util
import json
import math
import os
import sys
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]

# Пороги решения -- именованные константы, а не магические числа в логике.
SNAP_PRIORITY_MIN_MARGIN = 0.2
SNAP_PRIORITY_MIN_CONFIDENCE = 0.4
MAX_SNAP_CANDIDATES = 32
MIN_SNAP_CANDIDATES = 2

DEFAULT_SNAP_PRIORITY_TIMEOUT = 15.0
PROBABILITY_TOLERANCE = 0.01
# Margin считается из float-вероятностей: ровно 0.2 может стать 0.1999...96.
MARGIN_EPSILON = 1e-9

# Шкала вопроса score: index уровня = вклад в ожидаемую оценку E.
SCORE_LEVELS = ("low", "normal", "urgent")

KILL_SWITCH_ENV = "HARNESS_SNAP_DECISIONS"
TIMEOUT_ENV = "SNAP_PRIORITY_TIMEOUT"
CORE_SCRIPTS_ENV = "HARNESS_CORE_SCRIPTS"

# Только policy-метаданные: ни SHA, ни title/body, ни токенов.
STATE_FIELDS = (
    "channel_id",
    "repository",
    "pr",
    "base_ref",
    "head_ref",
    "issue",
    "lane_remaining",
    "files",
)

DecideFn = Callable[[Mapping[str, Any], Sequence[dict[str, Any]]], Any]


# ------------------------------------------------------------------- helpers
def _number(value: Any) -> float | None:
    """Число из JSON/env-строки; None для мусора, bool и NaN/inf."""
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


def _timeout() -> float:
    """SNAP_PRIORITY_TIMEOUT; мусор/ноль/отрицательное -> документированный дефолт."""
    raw = os.environ.get(TIMEOUT_ENV)
    if raw is None or not str(raw).strip():
        return DEFAULT_SNAP_PRIORITY_TIMEOUT
    number = _number(raw)
    if number is None or number <= 0:
        return DEFAULT_SNAP_PRIORITY_TIMEOUT
    return number


def _kill_switch() -> bool:
    return os.environ.get(KILL_SWITCH_ENV, "").strip() == "0"


# ----------------------------------------------------------- lazy Snap client
def _core_script_dirs() -> list[Path]:
    """Где искать decision_model.py: env, затем core-checkout рядом с репо."""
    dirs: list[Path] = []
    raw = os.environ.get(CORE_SCRIPTS_ENV, "").strip()
    if raw:
        dirs.append(Path(raw).expanduser())
    dirs.append(ROOT / "core-checkout" / "scripts")
    dirs.append(ROOT.parent / "core-checkout" / "scripts")
    return dirs


def _load_decision_model() -> Any | None:
    """Лениво загрузить decision_model из core-checkout; None, если недоступен."""
    seen: set[Path] = set()
    for directory in _core_script_dirs():
        for candidate in (directory, directory / "scripts"):
            path = candidate / "decision_model.py"
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if resolved in seen or not resolved.is_file():
                continue
            seen.add(resolved)
            spec = importlib.util.spec_from_file_location(
                "_fah_core_decision_model", resolved
            )
            if spec is None or spec.loader is None:
                continue
            module = importlib.util.module_from_spec(spec)
            try:
                spec.loader.exec_module(module)
            except Exception:  # noqa: BLE001 - битый core-checkout = no-op режим
                continue
            return module
    return None


_LEGACY_WARNED = False


def _warn_legacy_client() -> None:
    """Один раз сказать в stderr, что core-клиент ещё не Nemotron."""
    global _LEGACY_WARNED
    if _LEGACY_WARNED:
        return
    _LEGACY_WARNED = True
    print(
        "snap_priority: core-checkout decision_model is not the Nemotron "
        "client; Snap priority disabled (HARNESS_DECISION_* applies only to "
        "the local client)",
        file=sys.stderr,
    )


def _snap_decide() -> DecideFn | None:
    """decide_fn поверх decision_model.decide с таймаутом priority-слоя."""
    module = _load_decision_model()
    if module is None:
        return None
    if getattr(module, "DEFAULT_PROVIDER", "") != "nvidia":
        # Legacy SubQ-клиент в core-checkout: не выдаём его за Nemotron и не
        # трогаем чужие SUBQ_* env -- честный no-op до перехода core.
        _warn_legacy_client()
        return None
    timeout = _timeout()

    def decide(state: Mapping[str, Any], questions: Sequence[dict[str, Any]]) -> Any:
        return module.decide(dict(state), list(questions), timeout=timeout)

    return decide


# --------------------------------------------------------------------- input
def _candidate_ids(candidate_ids: Iterable[str]) -> list[str] | None:
    """Уникальные непустые id в детерминированном порядке или None."""
    if candidate_ids is None or isinstance(candidate_ids, str):
        return None
    try:
        items = list(candidate_ids)
    except TypeError:
        return None
    if not all(isinstance(item, str) and item for item in items):
        return None
    unique = sorted(set(items))
    if len(unique) != len(items):
        # Дубликаты неоднозначны: не угадываем, отдаём fallback вызывающего.
        return None
    if not MIN_SNAP_CANDIDATES <= len(unique) <= MAX_SNAP_CANDIDATES:
        return None
    return unique


def _policy_state(state: Any, ids: Sequence[str]) -> dict[str, dict[str, Any]] | None:
    """Белый список policy-полей на каждый канал; None для не-mapping state."""
    if state is None:
        state = {}
    if not isinstance(state, Mapping):
        return None
    sanitized: dict[str, dict[str, Any]] = {}
    for channel_id in ids:
        raw = state.get(channel_id)
        if raw is None:
            raw = {}
        if not isinstance(raw, Mapping):
            return None
        entry: dict[str, Any] = {"channel_id": channel_id}
        for field in STATE_FIELDS:
            if field in raw and raw[field] is not None:
                entry[field] = raw[field]
        try:
            json.dumps(entry)
        except (TypeError, ValueError):
            return None
        sanitized[channel_id] = entry
    return sanitized


def _questions(
    ids: Sequence[str], state: Mapping[str, Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """По одному score-вопросу на канал; instructions несут id, repo и PR."""
    questions: list[dict[str, Any]] = []
    for index, channel_id in enumerate(ids):
        entry = state[channel_id]
        repository = str(entry.get("repository") or "unknown")
        pr = entry.get("pr")
        pr_text = f"PR #{pr}" if pr else "PR unknown"
        issue = entry.get("issue")
        issue_text = f"; issue #{issue}" if issue else ""
        questions.append(
            {
                "name": f"priority_{index}",
                "type": "score",
                "instructions": (
                    f"channel_id={channel_id}; repo={repository}; {pr_text}"
                    f"{issue_text}. Насколько срочно мержить этот канал: "
                    "0 = низкий приоритет, 1 = обычный, 2 = срочный."
                ),
                "criteria": list(SCORE_LEVELS),
            }
        )
    return questions


# -------------------------------------------------------------------- answers
def _probabilities(value: Any) -> list[float] | None:
    """Вероятности уровней 0..2 по порядку или None для мусора."""
    if not isinstance(value, Mapping) or not value:
        return None
    levels: list[float | None] = [None] * len(SCORE_LEVELS)
    for key, raw in value.items():
        if isinstance(key, str) and key in SCORE_LEVELS:
            index = SCORE_LEVELS.index(key)
        else:
            number = _number(key)
            if number is None or number != int(number):
                return None
            index = int(number)
            if not 0 <= index < len(SCORE_LEVELS):
                return None
        if levels[index] is not None:
            return None
        probability = _number(raw)
        if probability is None or not 0.0 <= probability <= 1.0:
            return None
        levels[index] = probability
    if any(level is None for level in levels):
        return None
    probabilities = [float(level) for level in levels]
    if abs(sum(probabilities) - 1.0) > PROBABILITY_TOLERANCE:
        return None
    return probabilities


def _expected(probabilities: Sequence[float]) -> float:
    """E = sum(level * p_level); уровень -- позиция в SCORE_LEVELS."""
    return sum(level * probability for level, probability in enumerate(probabilities))


def _rank_from_answers(
    answers: Any,
    ids: Sequence[str],
    expected_out: dict[str, float] | None = None,
) -> list[str] | None:
    if not isinstance(answers, Mapping):
        return None
    expected_names = [f"priority_{index}" for index in range(len(ids))]
    if set(answers) != set(expected_names):
        return None
    scored: list[tuple[float, str]] = []
    for index, channel_id in enumerate(ids):
        answer = answers[f"priority_{index}"]
        if not isinstance(answer, Mapping):
            return None
        confidence = _number(answer.get("confidence"))
        if confidence is None or confidence < SNAP_PRIORITY_MIN_CONFIDENCE:
            return None
        probabilities = _probabilities(answer.get("probabilities"))
        if probabilities is None:
            return None
        scored.append((_expected(probabilities), channel_id))
    scored.sort(key=lambda item: (-item[0], item[1]))
    if expected_out is not None:
        # Audit-оценки E отдаются и при fallback по margin: вызывающий видит,
        # что Snap ответил, но разрыв оказался слишком мал для смены порядка.
        expected_out.update({channel_id: score for score, channel_id in scored})
    margin = scored[0][0] - scored[1][0]
    if margin + MARGIN_EPSILON < SNAP_PRIORITY_MIN_MARGIN:
        return None
    ordered = [channel_id for _, channel_id in scored]
    if sorted(ordered) != list(ids):  # защита: rank только переставляет
        return None
    return ordered


# --------------------------------------------------------------------- public
def rank_ready(
    state: Any,
    candidate_ids: Iterable[str],
    decide_fn: DecideFn | None = None,
    *,
    expected_out: dict[str, float] | None = None,
) -> list[str] | None:
    """Приоритет готовых каналов через Snap или None для deterministic fallback.

    ``state`` -- policy-метаданные каналов (см. STATE_FIELDS), ``candidate_ids``
    -- готовые каналы. ``decide_fn(state, questions)`` подменяется в тестах;
    без него используется ленивый decision-клиент из core-checkout.

    ``expected_out`` -- необязательный audit-словарь: при валидном ответе Snap
    заполняется ``{channel_id: E}`` (ожидаемая оценка), не влияя на контракт
    возврата. Это только наблюдаемость: решение принимается по возвращённому
    порядку, а не по audit'у.
    """
    ids = _candidate_ids(candidate_ids)
    if ids is None or _kill_switch():
        return None
    policy_state = _policy_state(state, ids)
    if policy_state is None:
        return None
    decide = decide_fn if decide_fn is not None else _snap_decide()
    if decide is None:
        return None
    questions = _questions(ids, policy_state)
    try:
        answers = decide(policy_state, questions)
    except Exception:  # noqa: BLE001 - недоступность Snap = fallback, не падение
        return None
    return _rank_from_answers(answers, ids, expected_out)
