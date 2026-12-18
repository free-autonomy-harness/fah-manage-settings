"""Выбор потока ревью для dispatch meta-review (схема владельца 2026-12-17).

Все meta-review выполняются в fah-verify через ОДИН NVIDIA API key;
параллельные ревью распределяются по декларативным потокам (1: minimax →
glm, 2: inkling → mistral, 3: kimi, 4: subq → savant). Источник правды
списка потоков и моделей — ``fah-verify: scripts/review_streams.py``.

Выбор потока dispatcher'ом — по ФАКТИЧЕСКИ занятым id из lease-check-runs
(``meta-review-stream-lease``) на закреплённом anchor-коммите fah-verify
(первый коммит репозитория — не дрейфует при движении main). Без
count-аппроксимаций: занято то, что реально держит активная lease (status
queued/in_progress, created_at внутри TTL). Канон UVA-12: lowest-numbered
free stream; исчерпание всех потоков dispatcher'ом НЕ маскируется — он
отправляет dispatch без stream-полей, и ревьюер даёт явную fail-closed
capacity-ошибку (verdict unavailable).

Гонка между dispatcher'ами снимается ревьюером: свежий список lease'ов на
старте ревью даёт lowest free, а тай-брейк созданных lease — по id (меньший
id побеждает). Выбор потока dispatcher'ом — оптимизация, а не гейт: ошибка
API возвращает ``None`` и dispatch уходит без stream (ревьюер выберет поток
сам); cached-reject/unavailable семантика гейтов не меняется.

Модуль дублирует fah-core: scripts/review_stream_dispatch.py и константы
fah-verify намеренно: репозитории разделены, общих пакетов у merger'а и
ревьюера нет; расхождение ловится тестами (структура lease + anchor).
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

# Lease-константы схемы (источник правды — fah-verify
# scripts/review_streams.py; расхождение = несовместимый выбор потока).
META_REVIEW_WORKFLOW_FILE = "meta-review.yml"
LEASE_CHECK_NAME = "meta-review-stream-lease"
LEASE_ANCHOR_SHA = "886c68151da5851f26d4b49812c4dcaddc570253"
LEASE_TTL_SECONDS = 2700

# Число декларативных потоков ревью. Источник правды — fah-verify;
# при расширении списка потоков там значение здесь обновляется тем же PR.
REVIEW_STREAM_COUNT = 4

_TITLE_STREAM_RE = re.compile(r"\bstream=(\d+)\b")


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


def list_busy_review_streams(
    gh: Any, verify_repo: str, *, now_ts: float | None = None
) -> list[int] | None:
    """Фактически занятые потоки из активных lease fah-verify.

    Lease = check run ``LEASE_CHECK_NAME`` на anchor-коммите, статус
    queued/in_progress, created_at внутри TTL, валидный ``stream=<N>`` в
    ``output.title`` (так заголовок отдаёт live API check-runs). Любая
    ошибка API/неожиданный payload → ``None`` (fail-soft:
    выбор потока не гейт; dispatch уйдёт без stream-полей).
    """
    if now_ts is None:
        now_ts = datetime.now(timezone.utc).timestamp()
    busy: set[int] = set()
    for status in ("in_progress", "queued"):
        try:
            data = gh.get(
                f"/repos/{verify_repo}/commits/{LEASE_ANCHOR_SHA}/check-runs"
                f"?check_name={LEASE_CHECK_NAME}&status={status}"
                f"&filter=all&per_page=100"
            )
        except Exception:  # noqa: BLE001 — выбор потока не должен ронять dispatch
            return None
        if not isinstance(data, dict):
            return None
        for run in data.get("check_runs") or []:
            if not isinstance(run, dict):
                continue
            if str(run.get("name") or "") != LEASE_CHECK_NAME:
                continue
            created = _parse_created_at(run.get("created_at"))
            if created is None or (now_ts - created) > LEASE_TTL_SECONDS:
                continue
            output = run.get("output")
            title = output.get("title") if isinstance(output, dict) else None
            match = _TITLE_STREAM_RE.search(str(title or ""))
            if match is None:
                continue
            busy.add(int(match.group(1)))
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
    """
    busy = list_busy_review_streams(gh, verify_repo)
    if busy is None:
        return None, None, None
    free = [sid for sid in range(1, REVIEW_STREAM_COUNT + 1) if sid not in busy]
    if not free:
        return None, busy, None
    stream = free[0]
    fallbacks = [
        str(sid) for sid in range(1, REVIEW_STREAM_COUNT + 1) if sid != stream
    ]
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
