"""Выбор потока ревью для dispatch meta-review (схема владельца 2026-12-17).

Все meta-review выполняются в fah-verify через NVIDIA API key; NVIDIA-потоки
(1-4 и 6) идут на Nemotron 3.5 Super, поток 5 -- резерв FreeLLMAPI (модель
auto, свой key_env). Источник
правды списка потоков и моделей — ``fah-verify: scripts/review_streams.py``
(``review.streams`` в ``fah.config.yml``).

Выбор потока dispatcher'ом — по ФАКТИЧЕСКИ занятым id из lease-check-runs
(``meta-review-stream-lease``) на закреплённом anchor-коммите fah-verify
(первый коммит репозитория — не дрейфует при движении main). Без
count-аппроксимаций: занято то, что реально держит активная lease (status
queued/in_progress, timestamp внутри TTL). Канон UVA-12: lowest-numbered
free stream; исчерпание всех потоков dispatcher'ом НЕ маскируется — он
отправляет dispatch без stream-полей, и ревьюер даёт явную fail-closed
capacity-ошибку (verdict unavailable).

Гонка между dispatcher'ами снимается ревьюером: свежий список lease'ов на
старте ревью даёт lowest free, а тай-брейк созданных lease — по id (меньший
id побеждает). Выбор потока dispatcher'ом — оптимизация, а не гейт: ошибка
API (сеть/HTTP) возвращает ``None`` и dispatch уходит без stream (ревьюер
выберет поток сам); cached-reject/unavailable семантика гейтов не меняется.
Мусорный payload (``check_runs`` не список, битые поля lease) НЕ
маскируется: ``ReviewStreamPayloadError`` (fail-closed) вместо тихого
dispatch без stream.

Модуль дублирует константы и парсинг lease из fah-verify намеренно:
репозитории разделены, общих пакетов у merger'а и ревьюера нет;
расхождение ловится тестами (структура lease + anchor). Единственный
источник констант схемы в этом модуле — ``STREAM_ANCHOR``; второй копии
литералов в коде нет, а тест пиннит точные значения.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any


class StreamAnchorError(RuntimeError):
    """Невалидный ``STREAM_ANCHOR``: схема потоков/lease не по контракту."""


class ReviewStreamPayloadError(RuntimeError):
    """Мусорный payload check-runs: явный отказ вместо тихого выбора потока.

    Наследуется от ``RuntimeError``, чтобы вызывающие (manual_dev_merge /
    kernel_merge main) получали документированный non-zero отказ, а не
    неожиданный ``TypeError``/``KeyError``.
    """


# Единственный источник констант схемы streams в этом модуле. ``anchor_sha``
# задаёт ТОЛЬКО verify-копия (fah-verify: scripts/review_streams.py); manage
# его не меняет, а сверяет (drift = несовместимый выбор потока).
STREAM_ANCHOR: dict[str, Any] = {
    "anchor_sha": "886c68151da5851f26d4b49812c4dcaddc570253",
    "lease_check_name": "meta-review-stream-lease",
    "lease_ttl_seconds": 2700,
    "lease_per_page": 100,
    # Зеркало fah-verify fah.config.yml review.streams (владелец
    # 2026-12-22: все NVIDIA-потоки на Nemotron; поток 5 -- резерв
    # freellmapi/auto). Lease со stream 6 при старом якоре (1-4) ронял
    # merger fail-closed (anchor drift на живых дублях 2026-12-23).
    "streams": [
        {"stream": 1, "models": ["nvidia/nemotron-3-ultra-550b-a55b"]},
        {"stream": 2, "models": ["nvidia/nemotron-3-ultra-550b-a55b"]},
        {"stream": 3, "models": ["nvidia/nemotron-3-ultra-550b-a55b"]},
        {"stream": 4, "models": ["nvidia/nemotron-3-ultra-550b-a55b"]},
        {"stream": 5, "models": ["freellmapi/auto"]},
        {"stream": 6, "models": ["nvidia/nemotron-3-ultra-550b-a55b"]},
        {"stream": 7, "models": ["nvidia/nemotron-3-ultra-550b-a55b"]},
        {"stream": 8, "models": ["nvidia/nemotron-3-ultra-550b-a55b"]},
        {"stream": 9, "models": ["nvidia/nemotron-3-ultra-550b-a55b"]},
        {"stream": 10, "models": ["nvidia/nemotron-3-ultra-550b-a55b"]},
    ],
}

_ANCHOR_KEYS = frozenset(
    {
        "anchor_sha",
        "lease_check_name",
        "lease_ttl_seconds",
        "lease_per_page",
        "streams",
    }
)
_STREAM_ENTRY_KEYS = frozenset({"stream", "models"})
_ANCHOR_SHA_RE = re.compile(r"[0-9a-f]{40}")

# Статусы, при которых check run считается активной lease. Ответ API с любым
# другим статусом поток не занимает (серверный filter=status не гарантия).
_ACTIVE_LEASE_STATUSES = ("in_progress", "queued")

# Точная форма заголовка lease: live API отдаёт ``stream=<N>`` в
# ``output.title``; verify-копия добавляет `` key_env=<NAME>`` (только имя
# ключа, значение туда не попадает). Знак допускается, чтобы мусорный
# ``stream=0``/отрицательный отсеивался явно (не учитывается), а не
# парсился молча. Любой другой хвост — мусор, а не «почти валидный» title.
_TITLE_STREAM_RE = re.compile(r"stream=(-?\d+)(?: key_env=([A-Z][A-Z0-9_]*))?")


def validate_stream_anchor(anchor: Any) -> None:
    """Строгая валидация ``STREAM_ANCHOR``: любое отклонение — StreamAnchorError.

    Форма: ровно известные ключи; ``anchor_sha`` — 40 lowercase hex;
    ``lease_check_name`` — непустая строка; ``lease_ttl_seconds`` и
    ``lease_per_page`` — положительные int (не bool); ``streams`` — непустой
    список объектов ровно из ``stream``/``models``: уникальный положительный
    int, у каждого потока непустой список непустых строк-моделей.
    """
    if not isinstance(anchor, dict):
        raise StreamAnchorError(f"STREAM_ANCHOR is not an object: {anchor!r}")
    keys = set(anchor)
    if keys != _ANCHOR_KEYS:
        raise StreamAnchorError(
            f"STREAM_ANCHOR keys mismatch: missing={sorted(_ANCHOR_KEYS - keys)}, "
            f"unknown={sorted(keys - _ANCHOR_KEYS)}"
        )
    anchor_sha = anchor["anchor_sha"]
    if not isinstance(anchor_sha, str) or not _ANCHOR_SHA_RE.fullmatch(anchor_sha):
        raise StreamAnchorError(
            f"anchor_sha must be 40 lowercase hex chars: {anchor_sha!r}"
        )
    check_name = anchor["lease_check_name"]
    if not isinstance(check_name, str) or not check_name.strip():
        raise StreamAnchorError(
            f"lease_check_name must be a non-empty string: {check_name!r}"
        )
    for field in ("lease_ttl_seconds", "lease_per_page"):
        value = anchor[field]
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise StreamAnchorError(
                f"{field} must be a positive integer: {value!r}"
            )
    streams = anchor["streams"]
    if not isinstance(streams, list) or not streams:
        raise StreamAnchorError(f"streams must be a non-empty list: {streams!r}")
    seen: set[int] = set()
    for entry in streams:
        if not isinstance(entry, dict) or set(entry) != _STREAM_ENTRY_KEYS:
            raise StreamAnchorError(
                f"stream entry must be an object with exactly "
                f"stream/models: {entry!r}"
            )
        stream_id = entry["stream"]
        if (
            isinstance(stream_id, bool)
            or not isinstance(stream_id, int)
            or stream_id < 1
        ):
            raise StreamAnchorError(
                f"stream id must be a positive integer: {stream_id!r}"
            )
        if stream_id in seen:
            raise StreamAnchorError(f"duplicate stream id {stream_id}")
        seen.add(stream_id)
        models = entry["models"]
        if not isinstance(models, list) or not models:
            raise StreamAnchorError(
                f"stream {stream_id}: models must be a non-empty list: {models!r}"
            )
        for model in models:
            if not isinstance(model, str) or not model.strip():
                raise StreamAnchorError(
                    f"stream {stream_id}: model must be a non-empty string: "
                    f"{model!r}"
                )


validate_stream_anchor(STREAM_ANCHOR)

# Производные константы: значения берутся только из STREAM_ANCHOR, второй
# копии литералов нет. Имена LEASE_* сохранены для существующих импортов.
LEASE_CHECK_NAME: str = STREAM_ANCHOR["lease_check_name"]
LEASE_ANCHOR_SHA: str = STREAM_ANCHOR["anchor_sha"]
LEASE_TTL_SECONDS: int = STREAM_ANCHOR["lease_ttl_seconds"]
_LEASE_PER_PAGE: int = STREAM_ANCHOR["lease_per_page"]
STREAM_IDS: tuple[int, ...] = tuple(
    entry["stream"] for entry in STREAM_ANCHOR["streams"]
)
REVIEW_STREAM_COUNT: int = len(STREAM_IDS)


def _parse_created_at(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        moment = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _lease_timestamp(run: dict[str, Any], lease_id: int) -> float:
    """Timestamp создания lease: ``created_at``, иначе live-поле ``started_at``.

    Check-runs API не отдаёт ``created_at`` у check run (live-ответ содержит
    только ``started_at``/``completed_at``); ``created_at`` поддерживается
    для старых payload'ов/фейков. Мусор вместо timestamp у активной lease —
    явная ошибка, а не тихий пропуск потока.
    """
    created_raw = run.get("created_at")
    if created_raw is not None:
        created = _parse_created_at(created_raw)
        if created is None:
            raise ReviewStreamPayloadError(
                f"lease {lease_id} has invalid created_at {created_raw!r}"
            )
        return created
    started = _parse_created_at(run.get("started_at"))
    if started is None:
        raise ReviewStreamPayloadError(
            f"lease {lease_id} has neither valid created_at nor started_at"
        )
    return started


def _busy_stream_id(run: Any, *, now_ts: float) -> int | None:
    """Поток активной lease из check run; ``None`` = поток не держит.

    Жёсткая валидация формы активной lease (payload мусорный → явный
    ``ReviewStreamPayloadError``, без fallback и без тихого retry):

    - объект, имя ``LEASE_CHECK_NAME``, положительный int ``id``;
    - статус queued/in_progress: другой статус не занимает поток;
    - timestamp внутри TTL (старше TTL — умерший прогон, не занимает);
    - вложенный ``output.title`` точной формы ``stream=<N>``
      (опционально `` key_env=<NAME>`` — live-форма verify-копии);
    - ``stream < 1`` не занимает поток (мусорный 0/отрицательный).
    """
    if not isinstance(run, dict):
        raise ReviewStreamPayloadError(f"check-run is not an object: {run!r}")
    if run.get("status") not in _ACTIVE_LEASE_STATUSES:
        # Ответ API с другим статусом не делает поток занятым.
        return None
    if run.get("name") != LEASE_CHECK_NAME:
        raise ReviewStreamPayloadError(
            f"check-run {run.get('id')!r} has unexpected name "
            f"{run.get('name')!r}; expected {LEASE_CHECK_NAME!r}"
        )
    lease_id = run.get("id")
    if isinstance(lease_id, bool) or not isinstance(lease_id, int) or lease_id <= 0:
        raise ReviewStreamPayloadError(
            f"lease check-run has invalid id {lease_id!r}"
        )
    created = _lease_timestamp(run, lease_id)
    if (now_ts - created) > LEASE_TTL_SECONDS:
        # Lease старше TTL: умерший прогон capacity не держит.
        return None
    output = run.get("output")
    if not isinstance(output, dict):
        raise ReviewStreamPayloadError(
            f"lease {lease_id} output is not an object: {output!r}"
        )
    title = output.get("title")
    if not isinstance(title, str):
        raise ReviewStreamPayloadError(
            f"lease {lease_id} output.title is not a string: {title!r}"
        )
    match = _TITLE_STREAM_RE.fullmatch(title)
    if match is None:
        raise ReviewStreamPayloadError(
            f"lease {lease_id} output.title {title!r} is not exactly "
            "'stream=<N>' (optional ' key_env=<NAME>')"
        )
    stream = int(match.group(1))
    if stream < 1:
        return None
    if stream not in STREAM_IDS:
        raise ReviewStreamPayloadError(
            f"lease {lease_id} holds unknown stream {stream}; "
            f"STREAM_ANCHOR knows {STREAM_IDS} (anchor drift?)"
        )
    return stream


def list_busy_review_streams(
    gh: Any, verify_repo: str, *, now_ts: float | None = None
) -> list[int] | None:
    """Фактически занятые потоки из активных lease fah-verify.

    Lease = check run ``LEASE_CHECK_NAME`` на anchor-коммите, статус
    queued/in_progress, timestamp внутри TTL, валидный ``stream=<N>`` в
    ``output.title`` (так заголовок отдаёт live API check-runs), все
    страницы листинга (``filter=all``). Ошибка API (сеть/HTTP/не-объект
    ответ) → ``None`` (fail-soft: выбор потока не гейт; dispatch уйдёт без
    stream-полей). Мусорный payload внутри объекта →
    ``ReviewStreamPayloadError`` (fail-closed): тихого dispatch без stream
    на битом ответе нет.
    """
    if now_ts is None:
        now_ts = datetime.now(timezone.utc).timestamp()
    busy: set[int] = set()
    for status in _ACTIVE_LEASE_STATUSES:
        page = 1
        while True:
            try:
                data = gh.get(
                    f"/repos/{verify_repo}/commits/{LEASE_ANCHOR_SHA}/check-runs"
                    f"?check_name={LEASE_CHECK_NAME}&status={status}"
                    f"&filter=all&per_page={_LEASE_PER_PAGE}&page={page}"
                )
            except Exception:  # noqa: BLE001 — ошибка API не должна ронять dispatch
                return None
            if not isinstance(data, dict):
                # Не-объект от клиента = ошибка API/пустой ответ, не payload:
                # fail-soft, dispatch уйдёт без stream-полей.
                return None
            runs = data.get("check_runs")
            if not isinstance(runs, list):
                raise ReviewStreamPayloadError(
                    f"check-runs payload has non-list check_runs: {runs!r}"
                )
            for run in runs:
                stream = _busy_stream_id(run, now_ts=now_ts)
                if stream is not None:
                    busy.add(stream)
            if len(runs) < _LEASE_PER_PAGE:
                break
            page += 1
    return sorted(busy)


def select_review_stream(
    gh: Any, verify_repo: str
) -> tuple[int | None, list[int] | None, str | None]:
    """Свободный поток с наименьшим номером + ordered fallback metadata.

    Возвращает ``(stream, busy_stream_ids, fallback_streams)``:

    - ошибка API → ``(None, None, None)``: dispatch без stream-полей,
      ревьюер выберет поток сам по своим lease'ам;
    - все потоки заняты → ``(None, busy, None)``: dispatcher НЕ маскирует
      исчерпание (канон UVA-12) — ревьюер даст явную fail-closed
      capacity-ошибку;
    - иначе — lowest free и ordered fallback metadata.

    Мусорный payload lease'ов не маскируется: ``ReviewStreamPayloadError``
    пробрасывается вызывающему (fail-closed).
    """
    busy = list_busy_review_streams(gh, verify_repo)
    if busy is None:
        return None, None, None
    free = [sid for sid in STREAM_IDS if sid not in busy]
    if not free:
        return None, busy, None
    stream = free[0]
    fallbacks = [str(sid) for sid in STREAM_IDS if sid != stream]
    return stream, busy, ",".join(fallbacks)


def stream_payload_fields(
    stream: int | None,
    busy_stream_ids: list[int] | None,
    fallback_streams: str | None,
) -> dict[str, Any]:
    """Поля stream metadata для client_payload meta-review.

    Пустой dict при ``stream is None`` — payload совместим со старым
    ревьюером. ``assumed_busy`` — audit: на каком фактическом множестве
    занятых потоков dispatcher делал выбор (ревьюер сверяет со своим
    свежим списком lease'ов).
    """
    if stream is None:
        return {}
    fields: dict[str, Any] = {
        "stream": int(stream),
        "fallback_streams": str(fallback_streams or ""),
    }
    if busy_stream_ids:
        fields["assumed_busy"] = ",".join(str(sid) for sid in busy_stream_ids)
    return fields
