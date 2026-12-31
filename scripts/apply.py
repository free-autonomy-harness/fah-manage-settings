#!/usr/bin/env python3
"""Применить желаемые настройки GitHub и создать рабочие ветки по задачам.

Источник истины — settings.yml. Нет задач и нет изменений защиты -> выход 0.
"""
from __future__ import annotations

import argparse
import errno
import re
import sys
import urllib.parse
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

ALLOWED_TASK_AUTHORS = frozenset({"OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR"})

import yaml  # noqa: E402

from gh import GitHub, GitHubError  # noqa: E402
import harness_config as hc  # noqa: E402

# settings.yml — оператор-локальный доверенный конфиг из checkout'а;
# лимит выровнен с harness_config.MAX_FILE_BYTES (256 КиБ).
MAX_CONFIG_FILE_BYTES = hc.MAX_FILE_BYTES


def log(message: str) -> None:
    print(f"[manage] {message}", flush=True)


def _read_config_text(path: Path) -> str:
    """Прочитать settings.yml с лимитом байт (symlink-follow допустим)."""
    with path.open("rb") as fh:
        raw = fh.read(MAX_CONFIG_FILE_BYTES + 1)
    if len(raw) > MAX_CONFIG_FILE_BYTES:
        raise OSError(
            errno.EFBIG,
            f"config too large (> {MAX_CONFIG_FILE_BYTES} bytes; fail-closed): {path}",
        )
    return raw.decode("utf-8")


def load_manifest(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(_read_config_text(path))
    if not isinstance(data, dict) or data.get("version") != 1:
        raise RuntimeError(f"unsupported manifest: {path}")
    for key in ("owner", "task_repo", "task_label", "repositories", "targets"):
        if key not in data:
            raise RuntimeError(f"manifest missing key: {key}")
    return data


def protection_body(entry: dict[str, Any]) -> dict[str, Any]:
    p = entry.get("protection") or {}
    checks = [str(c) for c in (p.get("required_checks") or [])]
    require_pr = bool(p.get("require_pull_request", False))
    return {
        "required_status_checks": {"strict": False, "contexts": checks},
        "enforce_admins": bool(p.get("enforce_admins", False)),
        "required_pull_request_reviews": (
            {
                "required_approving_review_count": 0,
                "dismiss_stale_reviews": False,
                "require_code_owner_reviews": False,
            }
            if require_pr
            else None
        ),
        "restrictions": None,
        "allow_force_pushes": bool(p.get("allow_force_pushes", False)),
        "allow_deletions": bool(p.get("allow_deletions", False)),
        "block_creations": False,
        "required_conversation_resolution": False,
    }


def _enabled(value: Any) -> bool:
    if isinstance(value, dict):
        return bool(value.get("enabled", False))
    return bool(value)


def protection_matches(current: dict[str, Any], desired: dict[str, Any]) -> bool:
    cur_checks = (current.get("required_status_checks") or {}).get("contexts") or []
    des_checks = (desired.get("required_status_checks") or {}).get("contexts") or []
    if sorted(cur_checks) != sorted(des_checks):
        return False
    if bool((current.get("required_status_checks") or {}).get("strict", False)) != bool(
        (desired.get("required_status_checks") or {}).get("strict", False)
    ):
        return False
    if _enabled(current.get("enforce_admins")) != bool(desired.get("enforce_admins")):
        return False

    cur_reviews = current.get("required_pull_request_reviews")
    des_reviews = desired.get("required_pull_request_reviews")
    if bool(cur_reviews) != bool(des_reviews):
        return False
    if des_reviews:
        for key in (
            "required_approving_review_count",
            "dismiss_stale_reviews",
            "require_code_owner_reviews",
        ):
            if bool((cur_reviews or {}).get(key, 0)) != bool(des_reviews.get(key, 0)):
                return False

    for key in ("allow_force_pushes", "allow_deletions", "block_creations", "required_conversation_resolution"):
        if _enabled(current.get(key)) != bool(desired.get(key)):
            return False
    if bool(current.get("restrictions")) != bool(desired.get("restrictions")):
        return False
    return True


def discovered_entries(api: GitHub, manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Репозитории установки Admin App, явно не перечисленные в settings.yml."""
    if not bool(manifest.get("discover_repositories", False)):
        return []
    owner = str(manifest["owner"]).lower() + "/"
    explicit = {str(e.get("repo")).lower() for e in manifest["repositories"]}
    excluded = {str(r).lower() for r in manifest.get("exclude_repositories") or []}
    # Префиксы исключений: временные смоук-репо (harness-test-*) не должны
    # попадать под default_protection — они удаляются сразу после смоука.
    excluded_prefixes = tuple(
        str(p).lower() for p in manifest.get("exclude_prefixes") or []
    )
    protection = manifest.get("default_protection") or {}
    entries: list[dict[str, Any]] = []
    page = 1
    while True:
        data = api.get(f"/installation/repositories?per_page=100&page={page}") or {}
        repos = data.get("repositories") or []
        for repo in repos:
            full = str(repo.get("full_name") or "")
            full_lower = full.lower()
            name_lower = full_lower.split("/", 1)[-1]
            if (
                not full_lower.startswith(owner)
                or full_lower in explicit
                or full_lower in excluded
                or (excluded_prefixes and name_lower.startswith(excluded_prefixes))
            ):
                continue
            entries.append(
                {
                    "repo": full,
                    "branch": repo.get("default_branch") or "main",
                    "protection": protection,
                }
            )
        if len(repos) < 100:
            break
        page += 1
    return entries


class ProtectionError(RuntimeError):
    """Fail-closed сбой применения branch protection.

    Собирает сообщения вида ``<repo>: HTTP <code>`` по всем репозиториям,
    которые не удалось защитить, чтобы main завершился non-zero, но остальные
    репозитории успели обработаться. Токен в сообщения не попадает.
    """

    def __init__(self, failures: list[str]) -> None:
        self.failures = failures
        super().__init__("; ".join(failures))


def apply_protection(api: GitHub, manifest: dict[str, Any]) -> int:
    changed = 0
    failures: list[str] = []
    explicit = {str(entry.get("repo")).lower() for entry in manifest["repositories"]}
    entries = list(manifest["repositories"]) + discovered_entries(api, manifest)
    for entry in entries:
        repo = entry["repo"]
        branch = entry.get("branch", "main")
        # Репо из явного `repositories` -- контракт манифеста: сбой применения
        # защиты по нему fail-closed. Discovery-репо (вне списка) сохраняют
        # мягкий skip, чтобы один приватный репо без branch protection
        # (бесплатная org: «Upgrade to GitHub Pro...») не ронял весь cron.
        required = str(repo).lower() in explicit
        desired = protection_body(entry)
        try:
            current = api.get(f"/repos/{repo}/branches/{urllib.parse.quote(branch, safe='')}/protection")
        except GitHubError as exc:
            if exc.status == 404:
                current = None
            elif exc.status == 403 and not required:
                log(f"protection skipped: {repo}:{branch}: HTTP {exc.status} (outside repositories)")
                continue
            elif exc.status in (401, 403):
                # Молчаливый skip здесь означал бы, что манифест врёт о
                # защите. 401 (плохой токен) -- сбой всегда, даже для discovery.
                log(f"protection failed: {repo}: HTTP {exc.status}")
                failures.append(f"{repo}: HTTP {exc.status}")
                continue
            else:
                raise
        if current is not None and protection_matches(current, desired):
            log(f"protection ok: {repo}:{branch}")
            continue
        try:
            api.put(
                f"/repos/{repo}/branches/{urllib.parse.quote(branch, safe='')}/protection",
                desired,
            )
        except GitHubError as exc:
            if required or exc.status == 401:
                log(f"protection failed: {repo}: HTTP {exc.status}")
                failures.append(f"{repo}: HTTP {exc.status}")
                continue
            # Пустой discovery-репозиторий без ветки не должен ронять весь cron.
            log(f"protection skipped: {repo}:{branch}: HTTP {exc.status} (outside repositories)")
            continue
        changed += 1
        log(f"protection applied: {repo}:{branch}")
    if failures:
        raise ProtectionError(failures)
    return changed


def apply_pages(api: GitHub, manifest: dict[str, Any]) -> int:
    """GitHub Pages: source = GitHub Actions вместо legacy-ветки.

    Legacy build (Jekyll по ветке) публикует исходники, а не собранный bundle:
    приложение не стартует. Поэтому для target'ов с deployment переводим Pages
    на build_type=workflow.
    """
    changed = 0
    for entry in manifest["repositories"]:
        cfg = entry.get("pages") or {}
        if not isinstance(cfg, dict) or not _enabled(cfg):
            continue
        repo = str(entry["repo"])
        build_type = str(cfg.get("build_type") or "workflow")
        if build_type not in {"workflow", "legacy"}:
            log(f"pages skipped: {repo}: unknown build_type {build_type!r}")
            continue
        try:
            current = api.get(f"/repos/{repo}/pages")
        except GitHubError as exc:
            if exc.status != 404:
                log(f"pages skipped: {repo}: {exc}")
                continue
            current = None
        if current is None:
            try:
                api.post(f"/repos/{repo}/pages", {"build_type": build_type})
            except GitHubError as exc:
                log(f"pages skipped: {repo}: {exc}")
                continue
            changed += 1
            log(f"pages created: {repo} build_type={build_type}")
            continue
        if str(current.get("build_type") or "") == build_type:
            log(f"pages ok: {repo} build_type={build_type}")
            continue
        try:
            api.put(f"/repos/{repo}/pages", {"build_type": build_type})
        except GitHubError as exc:
            log(f"pages skipped: {repo}: {exc}")
            continue
        changed += 1
        log(f"pages applied: {repo} build_type={build_type}")
    return changed


def apply_homepage(api: GitHub, manifest: dict[str, Any]) -> int:
    """P4.4: homepage репозитория = ссылка на его GitHub Pages (для сайтов).

    Явный `homepage` в манифесте приоритетен; иначе выводится из
    `pages.enabled` как `https://<owner>.github.io/<repo>/`. Идемпотентно:
    PATCH только при расхождении.
    """
    owner = str(manifest.get("owner") or "")
    changed = 0
    for entry in manifest["repositories"]:
        repo = str(entry["repo"])
        name = repo.rsplit("/", 1)[-1]
        pages = entry.get("pages") or {}
        explicit = str(entry.get("homepage") or "").strip()
        if not explicit and not (isinstance(pages, dict) and _enabled(pages)):
            continue
        expected = explicit or (f"https://{owner}.github.io/{name}/" if owner else "")
        if not expected:
            continue
        try:
            current = api.get(f"/repos/{repo}")
        except GitHubError as exc:
            log(f"homepage skipped: {repo}: {exc}")
            continue
        if str(current.get("homepage") or "") == expected:
            log(f"homepage ok: {repo}")
            continue
        try:
            api.patch(f"/repos/{repo}", {"homepage": expected})
        except GitHubError as exc:
            log(f"homepage skipped: {repo}: {exc}")
            continue
        changed += 1
        log(f"homepage applied: {repo} -> {expected}")
    return changed


def target_alias(manifest: dict[str, Any], issue: dict[str, Any]) -> str | None:
    prefix = str(manifest.get("target_label_prefix", "target:"))
    for label in issue.get("labels", []):
        name = str(label.get("name") or "")
        if name.startswith(prefix):
            return name[len(prefix) :].strip()
    match = re.match(r"\s*\[([a-z0-9_-]+)\]", str(issue.get("title") or ""), re.IGNORECASE)
    return match.group(1).lower() if match else None


def task_branches(api: GitHub, manifest: dict[str, Any]) -> tuple[int, int]:
    repo = manifest["task_repo"]
    label = manifest["task_label"]
    prefix = str(manifest.get("task_branch_prefix", "harness/issue-"))
    created = 0
    skipped = 0
    tasks = api.list_issues(repo, state="open", labels=label)
    if not tasks:
        log(f"no {label} issues in {repo}; nothing to do")
        return 0, 0
    for issue in tasks:
        number = int(issue["number"])
        association = str(issue.get("author_association") or "").upper()
        if association not in ALLOWED_TASK_AUTHORS:
            log(f"issue #{number}: author {association} is not allowed, skipped")
            skipped += 1
            continue
        alias = target_alias(manifest, issue)
        target_repo = (manifest["targets"] or {}).get(alias or "") if alias else None
        if not target_repo:
            log(f"issue #{number}: unknown target {alias!r}, skipped")
            skipped += 1
            continue
        branch = f"{prefix}{number}"
        try:
            api.ref(target_repo, branch)
            log(f"branch exists: {target_repo}:{branch}")
            skipped += 1
            continue
        except GitHubError as exc:
            if exc.status != 404:
                raise
        default_branch = (api.get(f"/repos/{target_repo}") or {}).get("default_branch", "main")
        sha = api.ref(target_repo, default_branch)["object"]["sha"]
        api.create_branch(target_repo, branch, sha)
        created += 1
        log(f"branch created: {target_repo}:{branch} @ {sha[:12]}")
    return created, skipped


def cleanup_branches(api: GitHub, manifest: dict[str, Any]) -> int:
    repo = manifest["task_repo"]
    prefix = str(manifest.get("task_branch_prefix", "harness/issue-"))
    done = api.list_issues(repo, state="closed", labels="harness:done")
    removed = 0
    for issue in done:
        number = int(issue["number"])
        alias = target_alias(manifest, issue)
        target_repo = (manifest["targets"] or {}).get(alias or "") if alias else None
        if not target_repo:
            continue
        branch = f"{prefix}{number}"
        try:
            api.delete_branch(target_repo, branch)
            removed += 1
            log(f"branch cleaned: {target_repo}:{branch}")
        except GitHubError as exc:
            if exc.status not in (404, 422):
                raise
    return removed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", default=str(ROOT / "settings.yml"))
    parser.add_argument("--no-protection", action="store_true", help="only create task branches")
    parser.add_argument("--no-pages", action="store_true", help="skip GitHub Pages settings")
    parser.add_argument("--only-pages", action="store_true", help="apply only Pages settings")
    args = parser.parse_args(argv)

    manifest = load_manifest(Path(args.manifest))
    api = GitHub()
    if not api.token:
        if args.only_pages:
            # Pages-токен выдаётся отдельным шагом и может отсутствовать:
            # у Admin App нет права Pages. Тогда синхронизация build_type
            # невозможна, но это не повод ронять весь workflow.
            log("pages skipped: no token (Admin App has no Pages permission)")
            return 0
        print("error: GH_TOKEN is required", file=sys.stderr)
        return 1

    changed = 0
    protection_failures: list[str] = []
    if not args.no_protection:
        try:
            changed = apply_protection(api, manifest)
        except ProtectionError as exc:
            # Fail-closed: сообщаем и выходим non-zero в конце, но остальные
            # шаги (ветки задач, Pages, homepage) успевают выполниться.
            protection_failures = exc.failures
    pages_changed = 0 if args.no_pages else apply_pages(api, manifest)
    homepage_changed = 0 if args.only_pages else apply_homepage(api, manifest)
    created, skipped = (0, 0) if args.only_pages else task_branches(api, manifest)
    removed = 0 if args.only_pages else cleanup_branches(api, manifest)
    log(
        f"done: protection={changed} pages={pages_changed} homepage={homepage_changed} "
        f"branches_created={created} skipped={skipped} cleaned={removed}"
    )
    if protection_failures:
        for failure in protection_failures:
            print(f"error: branch protection failed: {failure}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
