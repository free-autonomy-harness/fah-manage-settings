#!/usr/bin/env python3
"""Доверенный merge SPEC PR (admin-путь).

Зачем: снимок требований проекта — data-файл, а не код. Его merge не должен
ждать человека: иначе жизненный цикл «verdict done -> требования в snapshot
-> надзор от спецификации» останавливается на ручном шаге, а харнес должен
работать 24/7 без владельца.

Жёсткий guard (fail-closed):
- allowlist файлов берётся из конфига (`spec_merge.allowed_files` в
  fah.config.yml; env-override `SPEC_MERGE_ALLOWED_FILES`), хардкода имён в
  guard-пути нет; `--allowed-files` может только СУЖАТЬ allowlist;
- список файлов PR читается ВСЕМИ страницами (pagination) с верхней
  границей `spec_merge.max_files` / `SPEC_MERGE_MAX_FILES` (по умолчанию
  1000); превышение — отказ, первая страница не считается полным списком;
- merge пришпилен к точному head SHA (`--head-sha`, 40 lowercase hex):
  сверка до проверки файлов и повторно непосредственно перед merge, плюс
  `sha` в payload merge (TOCTOU-защита на стороне GitHub);
- ветка в `main` закрыта branch protection (обязательные `harness/verify` и
  `external/verify`), поэтому здесь нужен admin-токен (у Admin App есть
  `Administration: write`), а `enforce_admins=false` позволяет обойти её.
  Обход защиты допустим только для data-файла: код в такой PR не попадёт —
  guard это проверяет.

Скрипт fail-soft по отношению к вызывающему: при отказе (403/405/не тот
файл/чужой SHA/превышен лимит) он возвращает ненулевой код и понятную
причину, а PR остаётся открытым — merge всё равно может сделать человек.
"""
from __future__ import annotations

import argparse
import errno
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gh import GitHub, GitHubError  # noqa: E402
import harness_config as hc  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_PATH = ROOT / "fah.config.yml"
CONFIG_SECTION = "spec_merge"
CONFIG_ALLOWED_FILES = "allowed_files"
CONFIG_MAX_FILES = "max_files"
ENV_ALLOWED_FILES = "SPEC_MERGE_ALLOWED_FILES"
ENV_MAX_FILES = "SPEC_MERGE_MAX_FILES"
DEFAULT_MAX_FILES = 1000
FILES_PER_PAGE = 100
HEAD_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
# fah.config.yml — оператор-локальный доверенный конфиг; лимит переиспользует
# harness_config.MAX_FILE_BYTES (256 КиБ).
MAX_CONFIG_FILE_BYTES = hc.MAX_FILE_BYTES


class SpecMergeError(RuntimeError):
    """Ошибка доверенного merge SPEC PR."""


@dataclass(frozen=True)
class SpecMergeConfig:
    """Декларативные настройки guard'а из fah.config.yml + env override."""

    allowed_files: tuple[str, ...]
    max_files: int


def _read_config_text(path: Path) -> str:
    """Прочитать fah.config.yml с лимитом байт (symlink-follow допустим)."""
    with path.open("rb") as fh:
        raw = fh.read(MAX_CONFIG_FILE_BYTES + 1)
    if len(raw) > MAX_CONFIG_FILE_BYTES:
        raise OSError(
            errno.EFBIG,
            f"config too large (> {MAX_CONFIG_FILE_BYTES} bytes; fail-closed): {path}",
        )
    return raw.decode("utf-8")


def _config_section(config_path: str | Path | None) -> dict[str, Any]:
    """Секция `spec_merge` из fah.config.yml (fail-closed на битом файле)."""
    path = DEFAULT_CONFIG_PATH if config_path is None else Path(config_path)
    try:
        raw = _read_config_text(path)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise SpecMergeError(f"cannot read {path}: {exc}") from exc
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - PyYAML в requirements.txt
        raise SpecMergeError("PyYAML is required to read fah.config.yml") from exc
    try:
        loaded = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise SpecMergeError(f"{path}: invalid YAML: {exc}") from exc
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise SpecMergeError(f"{path}: top-level mapping expected")
    section = loaded.get(CONFIG_SECTION)
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise SpecMergeError(f"{path}: {CONFIG_SECTION} must be a mapping")
    return section


def _parse_allowed_list(value: Any, *, source: str) -> tuple[str, ...]:
    if isinstance(value, str):
        items: list[Any] = value.split(",")
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise SpecMergeError(f"{source}: allowed_files должен быть списком имён")
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            raise SpecMergeError(f"{source}: элемент allowed_files не строка: {item!r}")
        name = item.strip()
        if name and name not in out:
            out.append(name)
    return tuple(out)


def load_config(
    env: Mapping[str, str] | None = None,
    *,
    config_path: str | Path | None = None,
) -> SpecMergeConfig:
    """Настройки guard'а: fah.config.yml -> env override -> валидация.

    Пустой allowlist (нет секции/файла и нет env) — fail-closed: встроенного
    списка имён файлов нет.
    """
    source: Mapping[str, str] = os.environ if env is None else env
    section = _config_section(config_path)

    env_allowed = str(source.get(ENV_ALLOWED_FILES) or "").strip()
    if env_allowed:
        allowed = _parse_allowed_list(env_allowed, source=ENV_ALLOWED_FILES)
    elif CONFIG_ALLOWED_FILES in section:
        raw_allowed = section[CONFIG_ALLOWED_FILES]
        if isinstance(raw_allowed, str) or not isinstance(raw_allowed, (list, tuple)):
            raise SpecMergeError(
                f"fah.config.yml: {CONFIG_SECTION}.{CONFIG_ALLOWED_FILES} "
                "должен быть списком имён файлов"
            )
        allowed = _parse_allowed_list(
            raw_allowed, source=f"{CONFIG_SECTION}.{CONFIG_ALLOWED_FILES}"
        )
    else:
        allowed = ()
    if not allowed:
        raise SpecMergeError(
            "allowlist пуст: задайте "
            f"{CONFIG_SECTION}.{CONFIG_ALLOWED_FILES} в fah.config.yml "
            f"или {ENV_ALLOWED_FILES} — merge запрещён"
        )

    env_max = str(source.get(ENV_MAX_FILES) or "").strip()
    if env_max:
        if not env_max.isdigit() or int(env_max) <= 0:
            raise SpecMergeError(
                f"{ENV_MAX_FILES} должен быть положительным целым: {env_max!r}"
            )
        max_files = int(env_max)
    elif CONFIG_MAX_FILES in section:
        raw_max = section[CONFIG_MAX_FILES]
        if isinstance(raw_max, bool) or not isinstance(raw_max, int) or raw_max <= 0:
            raise SpecMergeError(
                f"fah.config.yml: {CONFIG_SECTION}.{CONFIG_MAX_FILES} "
                f"должен быть положительным целым: {raw_max!r}"
            )
        max_files = raw_max
    else:
        max_files = DEFAULT_MAX_FILES

    return SpecMergeConfig(allowed_files=allowed, max_files=max_files)


def resolve_allowed(
    configured: tuple[str, ...], requested: str | None = None
) -> tuple[str, ...]:
    """Итоговый allowlist: запрошенный список может только сужать конфиг."""
    base = tuple(configured)
    if not base:
        raise SpecMergeError("allowlist пуст — merge запрещён")
    if requested is None:
        return base
    entries = tuple(
        dict.fromkeys(
            item.strip() for item in str(requested).split(",") if item.strip()
        )
    )
    if not entries:
        raise SpecMergeError(
            "--allowed-files пуст: сужение allowlist не задано — merge запрещён"
        )
    outside = [name for name in entries if name not in base]
    if outside:
        raise SpecMergeError(
            "--allowed-files может только сужать allowlist из "
            f"fah.config.yml/{ENV_ALLOWED_FILES}; вне allowlist: "
            f"{', '.join(outside)} — merge запрещён"
        )
    return entries


def validate_head_sha(value: str) -> str:
    """Строгий формат head SHA: ровно 40 lowercase hex-символов."""
    sha = str(value or "").strip()
    if not HEAD_SHA_RE.fullmatch(sha):
        raise SpecMergeError(
            "head SHA должен быть ровно 40 hex-символов в нижнем регистре: "
            f"{sha!r}"
        )
    return sha


def changed_files(
    gh: Any,
    repo: str,
    pr_number: int,
    *,
    max_files: int = DEFAULT_MAX_FILES,
) -> list[str]:
    """Список файлов PR со ВСЕХ страниц (pagination + верхняя граница)."""
    if max_files <= 0:
        raise SpecMergeError(f"max_files должен быть положительным: {max_files!r}")
    out: list[str] = []
    page = 1
    while True:
        data = gh.get(
            f"/repos/{repo}/pulls/{pr_number}/files"
            f"?per_page={FILES_PER_PAGE}&page={page}"
        )
        if data is None:
            data = []
        if not isinstance(data, list):
            raise SpecMergeError("GitHub вернул не список файлов PR")
        out.extend(
            str(item.get("filename") or "") for item in data if isinstance(item, dict)
        )
        if len(out) > max_files:
            raise SpecMergeError(
                f"PR меняет больше max_files={max_files} файлов — merge запрещён"
            )
        if len(data) < FILES_PER_PAGE:
            break
        page += 1
    return out


def check_files(files: list[str], allowed: tuple[str, ...]) -> None:
    """Guard: в PR только разрешённые data-файлы.

    Ничего лишнего (код, workflow, конфиг) в такой PR попасть не может —
    иначе обход branch protection стал бы дырой.
    """
    if not allowed:
        raise SpecMergeError("allowlist пуст — merge запрещён")
    unexpected = [name for name in files if name not in allowed]
    if unexpected:
        raise SpecMergeError(
            "PR меняет не только data-файл(ы) "
            f"{', '.join(allowed)}: {', '.join(unexpected)} — merge запрещён"
        )
    if not files:
        raise SpecMergeError("PR пустой — нечего мержить")


def fetch_pr(gh: Any, repo: str, pr_number: int) -> dict[str, Any]:
    """Свежий payload PR; неожиданный ответ — ошибка (fail-closed)."""
    pr = gh.get(f"/repos/{repo}/pulls/{pr_number}") or {}
    if not isinstance(pr, dict):
        raise SpecMergeError(f"GitHub вернул неожиданный payload PR #{pr_number}")
    return pr


def check_head(pr: dict[str, Any], expected: str) -> str:
    """Сверка head SHA PR с пином; расхождение — отказ merge."""
    actual = str((pr.get("head") or {}).get("sha") or "")
    if actual != expected:
        raise SpecMergeError(
            "head SHA PR не совпадает с пином: "
            f"ожидался {expected[:12]}, фактический {actual[:12] or 'пусто'} "
            "— merge запрещён"
        )
    return actual


def ensure_open(pr: dict[str, Any], pr_number: int) -> None:
    if pr.get("state") != "open" or pr.get("merged"):
        raise SpecMergeError(
            f"PR #{pr_number} уже не открыт перед merge "
            f"(state={pr.get('state')}) — merge запрещён"
        )


def ensure_head(gh: Any, repo: str, pr_number: int, expected: str) -> dict[str, Any]:
    """Перечитать PR непосредственно перед merge и сверить head SHA с пином."""
    pr = fetch_pr(gh, repo, pr_number)
    ensure_open(pr, pr_number)
    check_head(pr, expected)
    return pr


def merge_pr(
    gh: Any,
    repo: str,
    pr_number: int,
    *,
    head_sha: str,
    method: str = "squash",
    title: str = "",
    message: str = "",
) -> dict[str, Any]:
    """Слить PR с точным head SHA (payload `sha` + сверка до вызова)."""
    sha = validate_head_sha(head_sha)
    payload: dict[str, Any] = {"merge_method": method, "sha": sha}
    if title:
        payload["commit_title"] = title
    if message:
        payload["commit_message"] = message
    try:
        data = gh.put(f"/repos/{repo}/pulls/{pr_number}/merge", payload) or {}
    except GitHubError as exc:
        # 405/409 (конфликт/не тот sha) — не исключение для нас, а отказ merge.
        return {"merged": False, "message": f"GitHub API {exc.status}: {exc.body}"}
    if not isinstance(data, dict):
        raise SpecMergeError("неожиданный ответ GitHub на merge")
    return data


# Признаки конфликта ветки PR с base в ответах GitHub.
CONFLICT_MARKERS = ("merge conflict", "dirty", "out-of-date", "not mergeable")


def looks_like_conflict(reason: str) -> bool:
    text = str(reason).lower()
    return any(marker in text for marker in CONFLICT_MARKERS)


def rebase_pr(
    gh: Any,
    repo: str,
    pr_number: int,
    head_sha: str,
    *,
    poll: float = 3,
    timeout: float = 120,
    grace: float = 30,
    notes: list[str] | None = None,
) -> bool:
    """Один rebase ветки PR на актуальный base.

    True, если после rebase PR снова чистый (mergeable_state не dirty).
    Важно: сразу после update-branch state ещё dirty, пока rebase считается —
    поэтому dirty держим grace секунд, а не сдаёмся на первом опросе.
    Живой кейс: SPEC-снимок от тест-юзера конфликтует с свежим data-файлом в
    main (PR harness-sandbox#15, run 47491097832) — rebase чинит такой PR
    без ручного вмешательства.
    """
    if not head_sha:
        return False
    try:
        resp = gh.put(
            f"/repos/{repo}/pulls/{pr_number}/update-branch",
            {"expected_head_sha": head_sha},
        )
        if notes is not None:
            notes.append(f"update-branch: {str(resp)[:200]}")
    except Exception as exc:  # noqa: BLE001 — rebase best-effort, дальше merge решит
        if notes is not None:
            notes.append(f"update-branch failed: {type(exc).__name__}: {str(exc)[:200]}")
        return False
    deadline = time.monotonic() + timeout
    dirty_since: float | None = None
    while time.monotonic() < deadline:
        pr = gh.get(f"/repos/{repo}/pulls/{pr_number}") or {}
        if not isinstance(pr, dict):
            return False
        state = str(pr.get("mergeable_state") or "")
        if state in ("clean", "unstable", "has_hooks"):
            return True
        if state == "dirty":
            if dirty_since is None:
                dirty_since = time.monotonic()
            elif time.monotonic() - dirty_since > grace:
                return False
        else:
            # unknown и прочее — rebase ещё считается, dirty-счётчик сбрасываем.
            dirty_since = None
        time.sleep(poll)
    return False


def comment_on_pr(gh: Any, repo: str, pr_number: int, body: str) -> None:
    """Комментарий в PR; ошибка не роняет основной поток, но видна в логе."""
    try:
        gh.post(f"/repos/{repo}/issues/{pr_number}/comments", {"body": body})
    except Exception as exc:  # noqa: BLE001
        print(f"spec_merge: cannot comment PR #{pr_number}: {exc}", file=sys.stderr)


def close_pr(gh: Any, repo: str, pr_number: int) -> bool:
    """Закрыть PR (для устаревших снимков от ботов). Ошибка = False."""
    try:
        gh.patch(f"/repos/{repo}/issues/{pr_number}", {"state": "closed"})
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"spec_merge: cannot close PR #{pr_number}: {exc}", file=sys.stderr)
        return False


def merge_spec_pr(
    gh: Any,
    repo: str,
    pr_number: int,
    *,
    head_sha: str,
    allowed: tuple[str, ...],
    method: str,
    title: str,
    message: str,
    max_files: int = DEFAULT_MAX_FILES,
    notes: list[str] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Merge SPEC PR с одним rebase-retry при конфликте.

    Непосредственно перед merge PR перечитывается и head SHA сверяется с
    пином (TOCTOU). После rebase guard перепроверяется на новом head:
    файлы PR должны остаться data-only, а свежий head снова фиксируется
    сверкой прямо перед вторым merge.
    """
    ensure_head(gh, repo, pr_number, head_sha)
    data = merge_pr(
        gh, repo, pr_number, head_sha=head_sha, method=method, title=title, message=message
    )
    if data.get("merged") or not looks_like_conflict(str(data.get("message") or "")):
        return data, False
    rebase_attempted = rebase_pr(gh, repo, pr_number, head_sha, notes=notes)
    if not rebase_attempted:
        return data, True
    pr_after = fetch_pr(gh, repo, pr_number)
    ensure_open(pr_after, pr_number)
    new_head_sha = validate_head_sha(
        str((pr_after.get("head") or {}).get("sha") or "")
    )
    if new_head_sha != head_sha and notes is not None:
        notes.append(f"post-rebase head: {new_head_sha[:12]}")
    files = changed_files(gh, repo, pr_number, max_files=max_files)
    check_files(files, allowed)
    ensure_head(gh, repo, pr_number, new_head_sha)
    return (
        merge_pr(
            gh,
            repo,
            pr_number,
            head_sha=new_head_sha,
            method=method,
            title=title,
            message=message,
        ),
        True,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="owner/name целевого репо")
    parser.add_argument("--pr", required=True, type=int, help="номер PR")
    parser.add_argument(
        "--head-sha",
        required=True,
        help="ожидаемый head SHA PR (ровно 40 lowercase hex-символов)",
    )
    parser.add_argument(
        "--allowed-files",
        default=None,
        help=(
            "необязательное сужение allowlist из fah.config.yml "
            f"({CONFIG_ALLOWED_FILES}) / {ENV_ALLOWED_FILES} (через запятую)"
        ),
    )
    parser.add_argument("--merge-method", default="squash", choices=["squash", "merge", "rebase"])
    parser.add_argument("--title", default="")
    parser.add_argument("--message", default="")
    parser.add_argument("--out", default="", help="куда писать JSON-результат")
    args = parser.parse_args(argv)

    token = os.environ.get("GH_TOKEN", "").strip()
    if not token:
        print("spec_merge: env GH_TOKEN не задан", file=sys.stderr)
        return 1

    result: dict[str, Any] = {
        "repo": args.repo,
        "pr": args.pr,
        "merged": False,
    }
    try:
        head_pin = validate_head_sha(args.head_sha)
        result["head_sha"] = head_pin
        cfg = load_config()
        allowed = resolve_allowed(cfg.allowed_files, args.allowed_files)
        result["allowed_files"] = list(allowed)
        result["max_files"] = cfg.max_files
        gh = GitHub(token=token)
        pr = fetch_pr(gh, args.repo, args.pr)
        if pr.get("state") != "open":
            result["reason"] = f"PR уже не открыт (state={pr.get('state')})"
            result["merged"] = bool(pr.get("merged"))
            result["already_merged"] = bool(pr.get("merged"))
        elif pr.get("merged"):
            result["merged"] = True
            result["already_merged"] = True
            result["reason"] = "PR уже смержен"
        else:
            check_head(pr, head_pin)
            files = changed_files(gh, args.repo, args.pr, max_files=cfg.max_files)
            result["files"] = files
            check_files(files, allowed)
            notes: list[str] = []
            data, rebase_attempted = merge_spec_pr(
                gh,
                args.repo,
                args.pr,
                head_sha=head_pin,
                allowed=allowed,
                method=args.merge_method,
                title=args.title,
                message=args.message,
                max_files=cfg.max_files,
                notes=notes,
            )
            result["rebase_attempted"] = rebase_attempted
            if notes:
                result["rebase_notes"] = notes
            result["merged"] = bool(data.get("merged"))
            result["sha"] = data.get("sha")
            result["message"] = data.get("message")
            if not result["merged"]:
                result["reason"] = str(data.get("message") or "GitHub не слил PR")
                if rebase_attempted and looks_like_conflict(result["reason"]):
                    author = str((pr.get("user") or {}).get("login") or "")
                    body = (
                        "## spec-merge: конфликт с main\n\n"
                        "PR меняет только разрёшенный data-файл, но ветка конфликтует "
                        "с актуальным main, а rebase-retry (`update-branch`) не помог "
                        f"(ответ API: {result['reason'][:200]})."
                    )
                    if author.endswith("[bot]"):
                        body += (
                            "\n\nАвтор — бот харнеса, снимок требований будет пересоздан "
                            "следующим вердиктом тест-юзера: закрываю как устаревший."
                        )
                        result["closed"] = close_pr(gh, args.repo, args.pr)
                    comment_on_pr(gh, args.repo, args.pr, body)
    except SpecMergeError as exc:
        result["reason"] = str(exc)
        print(f"spec_merge: {exc}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001
        result["reason"] = f"{type(exc).__name__}: {str(exc)[:400]}"
        print(f"spec_merge: ошибка: {result['reason']}", file=sys.stderr)

    if args.out:
        Path(args.out).write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("merged") else 1


if __name__ == "__main__":
    raise SystemExit(main())
