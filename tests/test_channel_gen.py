"""Тесты ``channel_gen`` (PR1: scan/check; PR2: add/self + guard-editing;
PR3: cleanup + backlog-маркер + check --all).

Контракт: только GET (мутирующих методов нет by design), никаких записей в
GitHub, детерминированные вердикты scan и коды находок check (схема, дубли,
guard-множества, enabled-on-merged, drift, strict exit code, offline).
PR2: add/self по умолчанию dry-run (unified diff), ``--write`` применяет
изменения с post-write validation (load_policy + повторный парс guard +
счётчики) и авто-revert при любой ошибке; guard-правки — парсером по
якорям с балансом скобок, не догадкой о формате.
PR3: cleanup выключает enabled-каналы на merged/closed PR с audit-комментарием
и правкой guard enabled-set, уважает backlog-маркер §5.3 и не трогает
disabled audit-записи; ``check --all`` включает disabled в отчёт.
"""
from __future__ import annotations

import contextlib
import copy
import dataclasses
import datetime
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import channel_gen as cg  # noqa: E402
import manual_dev_merge as mdm  # noqa: E402
from gh import GitHubError  # noqa: E402

CORE = "free-autonomy-harness/fah-core"
WORK = "free-autonomy-harness/fah-work"
OAUTH = "free-autonomy-harness/dev-oauth"
SELF = "free-autonomy-harness/fah-manage-settings"
POLICY_FILES = ["manual-dev-channels.yml", "tests/test_manual_dev_merge.py"]


class Paginated:
    """Ответ списка с page-параметром (per_page=100)."""

    def __init__(self, items: list) -> None:
        self.items = items

    def page(self, number: int) -> list:
        start = (number - 1) * 100
        return self.items[start : start + 100]


class FakeGH:
    """GET-only double: мутирующих методов нет вообще."""

    def __init__(self) -> None:
        self.responses: dict[str, object] = {}
        self.calls: list[tuple[str, str]] = []

    def route(self, path: str, payload: object) -> None:
        self.responses[path] = payload

    def get(self, path: str):
        self.calls.append(("get", path))
        base = path.split("?", 1)[0]
        query = parse_qs(urlparse(path).query)
        if base not in self.responses:
            raise GitHubError(404, "Not Found", path)
        payload = self.responses[base]
        if callable(payload):
            payload = payload(query, path)
        if isinstance(payload, Paginated):
            payload = payload.page(int(query.get("page", ["1"])[0]))
        if isinstance(payload, Exception):
            raise payload
        return copy.deepcopy(payload)


def pull(
    number: int,
    *,
    head_ref: str | None = None,
    head_sha: str | None = None,
    base_ref: str = "main",
    draft: bool = False,
    mergeable: bool | None = True,
    mergeable_state: str | None = "clean",
    state: str = "open",
    merged_at: str | None = None,
    closed_at: str | None = None,
    merge_commit_sha: str | None = None,
    title: str = "PR title",
    body: str = "PR body",
    issue: int | None = None,
) -> dict:
    return {
        "number": number,
        "head": {"ref": head_ref or f"feat/pr-{number}", "sha": head_sha or f"{number:040x}"},
        "base": {"ref": base_ref},
        "draft": draft,
        "mergeable": mergeable,
        "mergeable_state": mergeable_state,
        "state": state,
        "merged_at": merged_at,
        "closed_at": closed_at,
        "merge_commit_sha": merge_commit_sha,
        "title": title,
        "body": body,
        "issue": issue,
    }


def file_entries(*names: str) -> list[dict]:
    return [{"filename": name, "status": "modified"} for name in names]


def check_runs(**statuses: str) -> dict:
    runs = []
    for index, (name, status) in enumerate(statuses.items(), start=1):
        if status == "missing":
            continue
        if status == "success":
            run = {
                "id": index,
                "name": name,
                "status": "completed",
                "conclusion": "success",
            }
        elif status == "pending":
            run = {
                "id": index,
                "name": name,
                "status": "in_progress",
                "conclusion": None,
            }
        else:
            run = {
                "id": index,
                "name": name,
                "status": "completed",
                "conclusion": status,
            }
        runs.append(run)
    return {"total_count": len(runs), "check_runs": runs}


def route_pr(
    gh: FakeGH,
    repo: str,
    pr: dict,
    *,
    files: list[str] | None = None,
    checks: dict[str, str] | None = None,
) -> None:
    number = pr["number"]
    sha = pr["head"]["sha"]
    gh.route(f"/repos/{repo}/pulls/{number}", pr)
    gh.route(
        f"/repos/{repo}/pulls/{number}/files",
        file_entries(*(files or ["src/a.py"])),
    )
    gh.route(
        f"/repos/{repo}/commits/{sha}/check-runs",
        check_runs(**(checks or {"test": "success"})),
    )


def channel_yaml(
    channel_id: str,
    *,
    enabled: bool = True,
    repo: str = CORE,
    pr: object = 1,
    head_ref: str | None = None,
    base_ref: str = "main",
    native: str = "[test]",
    paths: list[str] | None = None,
    comments: tuple[str, ...] = (),
) -> str:
    lines = [f"  {channel_id}:"]
    lines.extend(f"    # {comment}" for comment in comments)
    lines.append(f"    enabled: {'true' if enabled else 'false'}")
    lines.append(f"    repository: {repo}")
    lines.append(f"    base_ref: {base_ref}")
    lines.append(f"    head_ref: {head_ref or f'feat/pr-{pr}'}")
    lines.append(f"    pr: {pr}")
    lines.append(f"    native_checks: {native}")
    lines.append("    issue: null")
    lines.append("    issue_repo: null")
    if paths is None:
        lines.append("    allowed_paths: null")
    else:
        lines.append("    allowed_paths:")
        lines.extend(f"      - {path}" for path in paths)
    return "\n".join(lines)


def manifest_text(*blocks: str) -> str:
    return (
        "version: 1\nowner: free-autonomy-harness\nchannels:\n"
        + "\n\n".join(blocks)
        + "\n"
    )


def guard_text(ids: set[str], enabled: set[str]) -> str:
    id_lines = "\n".join(f'                "{item}",' for item in sorted(ids))
    enabled_lines = "\n".join(
        f'                "{item}",' for item in sorted(enabled)
    )
    return f'''"""Guard fixture."""
import unittest


class GuardTest(unittest.TestCase):
    def test_enabled_channels_are_exactly_the_current_open_wave(self) -> None:
        self.assertEqual(
            {{cid for cid, p in POLICIES.items() if p.enabled}},
            {{
{enabled_lines}
            }},
        )

    def test_required_channels_and_frozen_policy_are_exact(self) -> None:
        self.assertEqual(
            set(POLICIES),
            {{
{id_lines}
            }},
        )
'''


def guard_with_asserts(
    ids: set[str], enabled: set[str], asserts: dict[str, bool]
) -> str:
    """Guard fixture с точечными assertTrue/assertFalse по каналам."""
    id_lines = "\n".join(f'                "{item}",' for item in sorted(ids))
    enabled_lines = "\n".join(
        f'                "{item}",' for item in sorted(enabled)
    )
    assert_lines = "\n".join(
        f'        self.{"assertTrue" if value else "assertFalse"}('
        f'POLICIES["{cid}"].enabled)'
        for cid, value in asserts.items()
    )
    return f'''"""Guard fixture."""
import unittest


class GuardTest(unittest.TestCase):
    def test_enabled_channels_are_exactly_the_current_open_wave(self) -> None:
        self.assertEqual(
            {{cid for cid, p in POLICIES.items() if p.enabled}},
            {{
{enabled_lines}
            }},
        )

    def test_required_channels_and_frozen_policy_are_exact(self) -> None:
{assert_lines}
        self.assertEqual(
            set(POLICIES),
            {{
{id_lines}
            }},
        )
'''


class ChannelGenCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        # Запись в channel_gen проверяет чистоту worktree через git
        # (fail-closed вне репо): фикстуры живут в настоящем git-репо.
        self.git("init", "-q")

    def git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                "git",
                "-c",
                "user.name=channel-gen-test",
                "-c",
                "user.email=channel-gen@example.invalid",
                *args,
            ],
            cwd=self.dir,
            capture_output=True,
            text=True,
            check=True,
        )

    def write(self, name: str, text: str) -> Path:
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
        self.git("add", "--", name)
        self.git("commit", "-q", "--allow-empty", "-m", f"fixture: {name}")
        return path

    def generator(
        self,
        gh: FakeGH | None = None,
        *,
        manifest: str = "",
        guard: str | None = None,
        **kwargs,
    ) -> cg.ChannelGen:
        manifest_path = self.write("manual-dev-channels.yml", manifest)
        if guard is None:
            guard_path = self.dir / "missing-guard.py"
        else:
            guard_path = self.write("test_guard.py", guard)
        api = cg.ApiCache(gh) if gh is not None else None
        return cg.ChannelGen(
            api,
            cg.PolicyManifest(manifest_path),
            cg.GuardTest(guard_path),
            **kwargs,
        )


class ChannelIdTest(unittest.TestCase):
    def test_channel_id_from_repo_and_pr(self) -> None:
        self.assertEqual(cg.channel_id_for(CORE, 309), "core-309")
        self.assertEqual(cg.channel_id_for(WORK, 28), "fah-work-28")
        self.assertEqual(cg.channel_id_for(OAUTH, 7), "dev-oauth-7")
        # Свой же (repo, pr) не коллизия.
        self.assertEqual(
            cg.channel_id_for(CORE, 309, existing={"core-309": (CORE, 309)}),
            "core-309",
        )
        # Чужой PR на том же id требует явного override.
        existing = {"core-309": (CORE, 300)}
        with self.assertRaises(cg.ChannelGenError):
            cg.channel_id_for(CORE, 309, existing=existing)
        self.assertEqual(
            cg.channel_id_for(CORE, 309, existing=existing, override="legacy-309"),
            "legacy-309",
        )


class ScanTest(ChannelGenCase):
    def test_scan_classifies_candidates(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(
            channel_yaml("core-14", enabled=False, pr=14, head_ref="feat/pr-14")
        )
        gen = self.generator(gh, manifest=manifest)
        gh.route(
            f"/repos/{CORE}/pulls",
            Paginated([{"number": number} for number in (10, 11, 12, 13, 14, 15, 16, 17, 18)]),
        )
        route_pr(gh, CORE, pull(10))
        route_pr(gh, CORE, pull(11, mergeable_state="blocked"))
        route_pr(gh, CORE, pull(12, draft=True))
        route_pr(gh, CORE, pull(13, base_ref="feat/parent"))
        route_pr(gh, CORE, pull(14, head_ref="feat/pr-14"))
        route_pr(gh, CORE, pull(15), checks={"test": "failure"})
        route_pr(gh, CORE, pull(16, mergeable=False))
        route_pr(gh, CORE, pull(17, title="", body=""))
        # stacked приоритетнее draft.
        route_pr(gh, CORE, pull(18, draft=True, base_ref="feat/parent"))

        candidates = gen.scan([CORE])
        verdicts = {candidate.pr: candidate.verdict for candidate in candidates}
        self.assertEqual(
            verdicts,
            {
                10: "candidate",
                11: "candidate",
                12: "draft",
                13: "stacked",
                14: "existing",
                15: "missing-native",
                16: "not-mergeable",
                17: "missing-context",
                18: "stacked",
            },
        )
        blocked = next(c for c in candidates if c.pr == 11)
        self.assertIn("blocked", blocked.warnings)
        candidate = next(c for c in candidates if c.pr == 10)
        self.assertEqual(candidate.channel_id, "core-10")
        self.assertEqual(candidate.allowed_paths, ("src/a.py",))
        self.assertEqual(candidate.native, {"test": "success"})
        # --pr: без обхода списка и только запрошенный PR.
        only = gen.scan([CORE], [10])
        self.assertEqual([c.pr for c in only], [10])

    def test_scan_excludes_duplicate_head_ref(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(
            channel_yaml("core-5", enabled=False, pr=5, head_ref="feat/shared")
        )
        gen = self.generator(gh, manifest=manifest)
        route_pr(gh, CORE, pull(6, head_ref="feat/shared"))
        candidates = gen.scan([CORE], [6])
        self.assertEqual([c.verdict for c in candidates], ["duplicate-head"])
        self.assertIn("core-5", candidates[0].detail)

    def test_scan_closed_or_merged_pr_is_not_candidate(self) -> None:
        gh = FakeGH()
        gen = self.generator(gh)
        route_pr(gh, CORE, pull(20, state="closed"))
        route_pr(
            gh,
            CORE,
            pull(21, state="closed", merged_at="2026-12-17T09:40:50Z"),
        )
        candidates = gen.scan([CORE], [20, 21])
        self.assertEqual(
            [c.verdict for c in candidates], ["not-mergeable", "not-mergeable"]
        )
        self.assertIn("pr_state=closed", candidates[0].detail)

    def test_scan_missing_context_requires_no_issue(self) -> None:
        gh = FakeGH()
        gen = self.generator(gh)
        route_pr(gh, CORE, pull(30, title="", body=""))
        route_pr(gh, CORE, pull(31, title="", body="", issue=123))
        route_pr(gh, CORE, pull(32, title="Title", body="", issue=123))
        route_pr(gh, CORE, pull(33, title="Title", body=""))
        candidates = gen.scan([CORE], [30, 31, 32, 33])
        self.assertEqual(
            {c.pr: c.verdict for c in candidates},
            {
                30: "missing-context",
                31: "candidate",
                32: "candidate",
                33: "missing-context",
            },
        )

    def test_scan_id_collision_with_malformed_record(self) -> None:
        gh = FakeGH()
        # pr: ten не проходит строгую схему, но id core-10 уже занят записью.
        manifest = manifest_text(
            channel_yaml("core-10", enabled=False, pr="ten", head_ref="feat/bad")
        )
        gen = self.generator(gh, manifest=manifest)
        route_pr(gh, CORE, pull(10, head_ref="feat/live"))
        candidates = gen.scan([CORE], [10])
        self.assertEqual(candidates[0].channel_id, "core-10")
        self.assertIn("id-collision", candidates[0].warnings)


class CheckStaticTest(ChannelGenCase):
    def test_check_reports_duplicate_channel_key(self) -> None:
        manifest = manifest_text(
            channel_yaml("core-1", pr=1),
            channel_yaml("core-1", pr=2, head_ref="feat/other"),
        )
        gen = self.generator(
            FakeGH(),
            manifest=manifest,
            guard=guard_text({"core-1"}, {"core-1"}),
        )
        result = gen.check(offline=True)
        codes = [finding.code for finding in result.findings]
        self.assertIn("E-DUP-ID", codes)
        # PyYAML оставляет последний блок: strict schema не падает.
        self.assertNotIn("E-SCHEMA", codes)

    def test_check_reports_duplicate_repo_pr_and_head(self) -> None:
        blocks = (
            channel_yaml("core-1", pr=7, head_ref="feat/one"),
            channel_yaml("core-2", pr=7, head_ref="feat/two"),
            channel_yaml("core-3", pr=8, head_ref="feat/same"),
            channel_yaml("core-4", pr=9, head_ref="feat/same"),
        )
        ids = {"core-1", "core-2", "core-3", "core-4"}
        gen = self.generator(
            FakeGH(),
            manifest=manifest_text(*blocks),
            guard=guard_text(ids, ids),
        )
        codes = [finding.code for finding in gen.check(offline=True).findings]
        self.assertIn("E-DUP-PR", codes)
        self.assertIn("E-DUP-HEAD", codes)

    def test_check_superseded_duplicate_is_warning(self) -> None:
        # policy_ref не может править main-канал: дрейф allowed_paths оставляет
        # старую запись и добавляет новую с тем же repo+pr/head. Merger сверяет
        # пути точно, поэтому это warning, а не error.
        blocks = (
            channel_yaml("core-1", pr=7, head_ref="feat/one", paths=["a.py"]),
            channel_yaml(
                "core-1b", pr=7, head_ref="feat/one", paths=["a.py", "b.py"]
            ),
        )
        ids = {"core-1", "core-1b"}
        gen = self.generator(
            FakeGH(),
            manifest=manifest_text(*blocks),
            guard=guard_text(ids, ids),
        )
        result = gen.check(offline=True)
        codes = [finding.code for finding in result.findings]
        self.assertIn("W-DUP-PR", codes)
        self.assertIn("W-DUP-HEAD", codes)
        self.assertNotIn("E-DUP-PR", codes)
        self.assertNotIn("E-DUP-HEAD", codes)
        self.assertEqual(result.exit_code(), 0)

    def test_check_strict_keeps_superseded_duplicate_advisory(self) -> None:
        # W-DUP не повышается strict'ом: исторические superseded-записи не
        # удаляются (I6), иначе strict-CI вечно красный из-за audit-истории.
        blocks = (
            channel_yaml("core-1", pr=7, head_ref="feat/one", paths=["a.py"]),
            channel_yaml(
                "core-1b", pr=7, head_ref="feat/one", paths=["a.py", "b.py"]
            ),
        )
        ids = {"core-1", "core-1b"}
        gen = self.generator(
            FakeGH(),
            manifest=manifest_text(*blocks),
            guard=guard_text(ids, ids),
        )
        result = gen.check(offline=True, strict=True)
        self.assertEqual(result.counts(), {"error": 0, "warn": 2})
        self.assertEqual(result.exit_code(), 0)

    def test_check_superseded_duplicate_same_paths_is_error(self) -> None:
        # Одинаковые пути (или отсутствующий allowed_paths) -- настоящая
        # неоднозначность dispatch: остаётся error.
        blocks = (
            channel_yaml("core-1", pr=7, head_ref="feat/one", paths=["a.py"]),
            channel_yaml("core-1b", pr=7, head_ref="feat/one", paths=["a.py"]),
            channel_yaml("core-2", pr=8, head_ref="feat/two"),
            channel_yaml("core-2b", pr=8, head_ref="feat/two", paths=["b.py"]),
        )
        ids = {"core-1", "core-1b", "core-2", "core-2b"}
        gen = self.generator(
            FakeGH(),
            manifest=manifest_text(*blocks),
            guard=guard_text(ids, ids),
        )
        codes = [finding.code for finding in gen.check(offline=True).findings]
        self.assertIn("E-DUP-PR", codes)
        self.assertIn("E-DUP-HEAD", codes)
        self.assertNotIn("W-DUP-PR", codes)
        self.assertNotIn("W-DUP-HEAD", codes)

    def test_check_partial_path_duplicate_is_error(self) -> None:
        # Наборы путей должны быть попарно различны, а не просто содержать
        # >= 2 разных: при A, A, B две записи с A неразличимы для merger'а.
        blocks = (
            channel_yaml("core-1", pr=7, head_ref="feat/one", paths=["a.py"]),
            channel_yaml("core-2", pr=7, head_ref="feat/two", paths=["a.py"]),
            channel_yaml("core-3", pr=7, head_ref="feat/three", paths=["b.py"]),
        )
        ids = {"core-1", "core-2", "core-3"}
        gen = self.generator(
            FakeGH(),
            manifest=manifest_text(*blocks),
            guard=guard_text(ids, ids),
        )
        codes = [finding.code for finding in gen.check(offline=True).findings]
        self.assertIn("E-DUP-PR", codes)
        self.assertNotIn("W-DUP-PR", codes)

    def test_superseded_duplicate_warning_keeps_merger_exact_match(self) -> None:
        # W-DUP ничего не расширяет: merger сверяет allowed_paths точным
        # множеством (check_path_policy: actual != expected -> отказ), а
        # dispatch несёт exact expected_head_sha. Для конкретного file-set PR
        # подходит максимум одна из двух записей.
        old = mdm.ChannelPolicy(
            channel_id="core-1",
            enabled=True,
            repository=CORE,
            base_ref="main",
            head_ref="feat/one",
            pr=7,
            native_checks=("test",),
            issue=None,
            issue_repo=None,
            allowed_paths=("a.py",),
        )
        new = dataclasses.replace(
            old, channel_id="core-1b", allowed_paths=("a.py", "b.py")
        )
        pr_files = ["a.py", "b.py"]
        mdm.check_path_policy(pr_files, new)  # exact match -> проходит
        with self.assertRaises(mdm.ManualDevMergeError):
            mdm.check_path_policy(pr_files, old)  # вторая запись не матчится
        # Обратный file-set: проходит только старая запись.
        mdm.check_path_policy(["a.py"], old)
        with self.assertRaises(mdm.ManualDevMergeError):
            mdm.check_path_policy(["a.py"], new)

    def test_check_reports_guard_mismatch(self) -> None:
        manifest = manifest_text(
            channel_yaml("core-1", pr=1),
            channel_yaml("core-2", pr=2, enabled=False),
        )
        gen = self.generator(
            FakeGH(),
            manifest=manifest,
            guard=guard_text({"core-1"}, {"core-2"}),
        )
        codes = [finding.code for finding in gen.check(offline=True).findings]
        self.assertIn("E-GUARD-ID", codes)
        self.assertIn("E-GUARD-ENABLED", codes)

    def test_check_reports_invalid_schema(self) -> None:
        manifest = manifest_text(channel_yaml("core-1", pr=1, native="[]"))
        gen = self.generator(
            FakeGH(),
            manifest=manifest,
            guard=guard_text({"core-1"}, {"core-1"}),
        )
        result = gen.check(offline=True)
        codes = [finding.code for finding in result.findings]
        self.assertIn("E-SCHEMA", codes)
        self.assertIn("E-NATIVE-EMPTY", codes)
        self.assertEqual(result.exit_code(), 1)

    def test_missing_guard_is_warning_unless_required(self) -> None:
        gen = self.generator(
            FakeGH(), manifest=manifest_text(channel_yaml("core-1", pr=1))
        )
        relaxed = gen.check(offline=True)
        self.assertIn("W-NO-GUARD", [finding.code for finding in relaxed.findings])
        self.assertEqual(relaxed.exit_code(), 0)
        self.assertEqual(gen.check(offline=True, require_guard=True).exit_code(), 1)

    def test_check_offline_makes_no_api_calls(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(channel_yaml("core-1", pr=1))
        gen = self.generator(
            gh, manifest=manifest, guard=guard_text({"core-1"}, {"core-1"})
        )
        result = gen.check(offline=True)
        self.assertEqual(gh.calls, [])
        self.assertEqual(result.exit_code(), 0)

    def test_paths_unsorted_only_for_enabled_or_all(self) -> None:
        disabled = manifest_text(
            channel_yaml("core-1", pr=1, enabled=False, paths=["b.py", "a.py"])
        )
        gen = self.generator(
            FakeGH(), manifest=disabled, guard=guard_text({"core-1"}, set())
        )
        codes = [finding.code for finding in gen.check(offline=True).findings]
        self.assertNotIn("W-PATHS-UNSORTED", codes)
        # --all явно включает disabled audit-записи.
        codes_all = [
            finding.code
            for finding in gen.check(offline=True, all_records=True).findings
        ]
        self.assertIn("W-PATHS-UNSORTED", codes_all)
        enabled = manifest_text(
            channel_yaml("core-2", pr=2, paths=["b.py", "a.py"])
        )
        gen_enabled = self.generator(
            FakeGH(), manifest=enabled, guard=guard_text({"core-2"}, {"core-2"})
        )
        codes_enabled = [
            finding.code for finding in gen_enabled.check(offline=True).findings
        ]
        self.assertIn("W-PATHS-UNSORTED", codes_enabled)

    def test_guard_enabled_empty_literal_is_valid(self) -> None:
        manifest = manifest_text(
            channel_yaml("core-1", pr=1, enabled=False),
            channel_yaml("core-2", pr=2, enabled=False),
        )
        guard_path = self.write(
            "test_guard.py", guard_text({"core-1", "core-2"}, set())
        )
        guard = cg.GuardTest(guard_path)
        self.assertEqual(guard.literal_ids(cg.ENABLED_GUARD_TEST), set())
        gen = self.generator(FakeGH(), manifest=manifest, guard=guard.text)
        codes = [finding.code for finding in gen.check(offline=True).findings]
        self.assertNotIn("E-GUARD-ENABLED", codes)


class CheckLiveTest(ChannelGenCase):
    def test_check_reports_enabled_on_merged(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(
            channel_yaml("core-10", pr=10, head_ref="feat/ten"),
            channel_yaml(
                "core-11",
                pr=11,
                head_ref="feat/eleven",
                comments=(
                    "enabled-on-merged: dispatch pending; owner merge-queue; "
                    "since 2026-12-17",
                ),
            ),
        )
        ids = {"core-10", "core-11"}
        gen = self.generator(
            gh, manifest=manifest, guard=guard_text(ids, ids)
        )
        for number, head_ref in ((10, "feat/ten"), (11, "feat/eleven")):
            route_pr(
                gh,
                CORE,
                pull(
                    number,
                    head_ref=head_ref,
                    state="closed",
                    merged_at="2026-12-17T09:40:50Z",
                    mergeable=None,
                    mergeable_state=None,
                ),
            )
        result = gen.check()
        merged = [
            finding.channel
            for finding in result.findings
            if finding.code == "E-ENABLED-MERGED"
        ]
        backlog = [
            finding.channel
            for finding in result.findings
            if finding.code == "W-BACKLOG"
        ]
        self.assertEqual(merged, ["core-10"])
        self.assertEqual(backlog, ["core-11"])

    def test_check_reports_files_drift(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(
            channel_yaml(
                "core-10",
                pr=10,
                head_ref="feat/ten",
                paths=["src/a.py", "src/b.py"],
            )
        )
        gen = self.generator(
            gh, manifest=manifest, guard=guard_text({"core-10"}, {"core-10"})
        )
        route_pr(
            gh,
            CORE,
            pull(10, head_ref="feat/ten"),
            files=["src/a.py", "src/c.py"],
        )
        drift = [
            finding
            for finding in gen.check().findings
            if finding.code == "E-FILES-DRIFT"
        ]
        self.assertEqual(len(drift), 1)
        self.assertIn("missing ['src/b.py']", drift[0].detail)
        self.assertIn("extra ['src/c.py']", drift[0].detail)

    def test_check_reports_head_ref_drift(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(
            channel_yaml("core-10", pr=10, head_ref="feat/old")
        )
        gen = self.generator(
            gh, manifest=manifest, guard=guard_text({"core-10"}, {"core-10"})
        )
        route_pr(gh, CORE, pull(10, head_ref="feat/new"))
        channels = [
            finding.channel
            for finding in gen.check().findings
            if finding.code == "E-HEAD-REF"
        ]
        self.assertEqual(channels, ["core-10"])

    def test_check_strict_promotes_warnings(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(
            channel_yaml("core-10", pr=10, head_ref="feat/ten")
        )
        gen = self.generator(
            gh, manifest=manifest, guard=guard_text({"core-10"}, {"core-10"})
        )
        route_pr(gh, CORE, pull(10, head_ref="feat/ten"))
        relaxed = gen.check()
        self.assertFalse(
            [finding for finding in relaxed.findings if finding.code.startswith("E-")]
        )
        self.assertEqual(relaxed.exit_code(), 0)
        strict = gen.check(strict=True)
        self.assertEqual(strict.exit_code(), 1)
        payload = strict.as_json()
        self.assertEqual(set(payload), {"ok", "counts", "findings"})
        self.assertGreaterEqual(payload["counts"]["error"], 1)

    def test_check_all_includes_disabled_records(self) -> None:
        gh = FakeGH()
        marker = "enabled-on-merged: keep; owner me; since 2026-12-01"
        manifest = manifest_text(
            channel_yaml("core-1", pr=1, enabled=False, paths=["b.py", "a.py"]),
            channel_yaml(
                "core-2",
                pr=2,
                enabled=False,
                head_ref="feat/two",
                comments=(marker,),
            ),
        )
        gen = self.generator(
            gh,
            manifest=manifest,
            guard=guard_text({"core-1", "core-2"}, set()),
        )
        route_pr(gh, CORE, pull(2, head_ref="feat/two", state="closed",
                              merged_at="2026-12-01T00:00:00Z",
                              mergeable=None, mergeable_state=None))
        plain_codes = [f.code for f in gen.check().findings]
        self.assertNotIn("W-PATHS-UNSORTED", plain_codes)
        self.assertNotIn("W-BACKLOG", plain_codes)
        all_result = gen.check(all_records=True)
        all_codes = [f.code for f in all_result.findings]
        self.assertIn("W-PATHS-UNSORTED", all_codes)
        self.assertIn("W-BACKLOG", all_codes)
        self.assertEqual(all_result.exit_code(), 0)
        self.assertEqual(gen.check(all_records=True, strict=True).exit_code(), 1)

    def test_no_github_write_calls(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(
            channel_yaml("core-1", pr=1, enabled=False)
        )
        gen = self.generator(
            gh, manifest=manifest, guard=guard_text({"core-1"}, set())
        )
        gh.route(f"/repos/{CORE}/pulls", Paginated([{"number": 1}]))
        route_pr(gh, CORE, pull(1))
        gen.scan([CORE])
        gen.check()
        self.assertTrue(gh.calls)
        self.assertEqual({method for method, _ in gh.calls}, {"get"})

    def test_main_converts_network_runtime_error_to_exit_2(self) -> None:
        gh = FakeGH()
        manifest_path = self.write(
            "manual-dev-channels.yml",
            manifest_text(channel_yaml("core-1", pr=1)),
        )
        guard_path = self.write(
            "test_guard.py", guard_text({"core-1"}, {"core-1"})
        )
        gh.route(
            f"/repos/{CORE}/pulls/1",
            RuntimeError("network error for https://api.github.com: boom"),
        )
        stderr = io.StringIO()
        with (
            mock.patch.object(cg, "_make_gh", return_value=gh),
            contextlib.redirect_stderr(stderr),
        ):
            code = cg.main(
                ["check", "--manifest", str(manifest_path), "--test", str(guard_path)]
            )
        self.assertEqual(code, 2)
        self.assertIn("network error", stderr.getvalue())

    def test_dry_run_is_default_and_writes_nothing(self) -> None:
        gh = FakeGH()
        manifest_path = self.write(
            "manual-dev-channels.yml",
            manifest_text(channel_yaml("core-1", pr=1)),
        )
        guard_path = self.write(
            "test_guard.py", guard_text({"core-1"}, {"core-1"})
        )
        before_manifest = manifest_path.read_text(encoding="utf-8")
        before_guard = guard_path.read_text(encoding="utf-8")
        route_pr(gh, CORE, pull(1))
        gen = cg.ChannelGen(
            cg.ApiCache(gh),
            cg.PolicyManifest(manifest_path),
            cg.GuardTest(guard_path),
        )
        gen.scan([CORE], [1])
        gen.check()
        gen.check(offline=True)
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), before_manifest)
        self.assertEqual(guard_path.read_text(encoding="utf-8"), before_guard)
        stderr = io.StringIO()
        stdout = io.StringIO()
        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(stdout):
            code = cg.main(
                [
                    "check",
                    "--offline",
                    "--manifest",
                    str(manifest_path),
                    "--test",
                    str(guard_path),
                    "--write",
                ]
            )
        self.assertEqual(code, 0)
        self.assertIn("read-only", stderr.getvalue())
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), before_manifest)


class ScopeTest(ChannelGenCase):
    def test_cleanup_requires_live_api(self) -> None:
        # cleanup читает live PR-состояния: --offline = операционная ошибка.
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = cg.main(["cleanup", "--offline"])
        self.assertEqual(code, 2)
        self.assertIn("cleanup", stderr.getvalue())
        self.assertIn("live GitHub API", stderr.getvalue())


class GuardEditTest(ChannelGenCase):
    """§5.4: парсер guard-множеств по якорям + баланс скобок, не догадка."""

    ID = cg.ID_GUARD_TEST
    ENABLED = cg.ENABLED_GUARD_TEST

    def test_sorted_multiline_inserts_in_sorted_position(self) -> None:
        text = guard_text({"core-1", "core-309", "fah-work-2"}, {"core-1"})
        new = cg.guard_add_id(text, self.ID, "core-30")
        lines = new.splitlines()
        idx_1 = next(i for i, l in enumerate(lines) if '"core-1",' in l)
        idx_30 = next(i for i, l in enumerate(lines) if '"core-30",' in l)
        idx_309 = next(i for i, l in enumerate(lines) if '"core-309",' in l)
        self.assertTrue(idx_1 < idx_30 < idx_309)
        # Формат строки копирует соседей: 16 пробелов + двойные кавычки + запятая.
        self.assertIn('                "core-30",', lines)
        # enabled-множество не тронуто (в фикстуре оно идёт раньше id-set).
        enabled_part = new[: new.index(self.ID)]
        self.assertNotIn('"core-30"', enabled_part)

    def test_unsorted_literal_appends_at_end(self) -> None:
        text = (
            f"    def {self.ID}(self) -> None:\n"
            "        self.assertEqual(\n"
            "            set(POLICIES),\n"
            "            {\n"
            '                "core-309",\n'
            '                "core-1",\n'
            "            },\n"
            "        )\n"
        )
        new = cg.guard_add_id(text, self.ID, "core-2")
        self.assertIn('"core-1",\n                "core-2",', new)

    def test_append_after_last_element_without_comma_stays_separate(self) -> None:
        # Последний элемент без запятой: наивная вставка новой строки склеила бы
        # литералы в ОДИН элемент (implicit concatenation).
        text = (
            f"    def {self.ID}(self) -> None:\n"
            "        self.assertEqual(\n"
            "            set(POLICIES),\n"
            "            {\n"
            '                "core-1"\n'
            "            },\n"
            "        )\n"
        )
        new = cg.guard_add_id(text, self.ID, "core-2")
        compile("class Fixture:\n" + new, "<fixture>", "exec")
        self.assertIn('"core-1",', new)
        guard = cg.GuardTest(self.write("g.py", new))
        self.assertEqual(guard.element_ids(self.ID), {"core-1", "core-2"})

    def test_append_after_last_element_same_line_closing_brace(self) -> None:
        # Закрывающая скобка на строке последнего элемента: вставка идёт
        # перед ней, а не после.
        text = (
            f"    def {self.ID}(self) -> None:\n"
            "        self.assertEqual(\n"
            "            set(POLICIES),\n"
            "            {\n"
            '                "core-1"},\n'
            "        )\n"
        )
        new = cg.guard_add_id(text, self.ID, "core-2")
        compile("class Fixture:\n" + new, "<fixture>", "exec")
        guard = cg.GuardTest(self.write("g.py", new))
        self.assertEqual(guard.element_ids(self.ID), {"core-1", "core-2"})

    def test_implicit_concat_mutation_seen_by_ast_not_literal_scan(self) -> None:
        # Мутация: убрать запятую между элементами → literal-скан видит оба id
        # и compile проходит, но AST даёт один склеенный элемент.
        text = (
            f"    def {self.ID}(self) -> None:\n"
            "        self.assertEqual(\n"
            "            set(POLICIES),\n"
            "            {\n"
            '                "core-1",\n'
            '                "core-2",\n'
            "            },\n"
            "        )\n"
        )
        mutated = text.replace('"core-1",', '"core-1"')
        compile("class Fixture:\n" + mutated, "<fixture>", "exec")
        guard = cg.GuardTest(self.write("g.py", mutated))
        self.assertEqual(guard.literal_ids(self.ID), {"core-1", "core-2"})
        self.assertEqual(guard.element_ids(self.ID), {"core-1core-2"})

    def test_inline_literal_splices(self) -> None:
        template = (
            f"    def {self.ID}(self) -> None:\n"
            "        self.assertEqual(set(POLICIES), {\"a\", \"b\"})\n"
        )
        self.assertEqual(
            cg.guard_add_id(template, self.ID, "c"),
            template.replace('{"a", "b"}', '{"a", "b", "c"}'),
        )
        self.assertEqual(
            cg.guard_add_id(template, self.ID, "0"),
            template.replace('{"a", "b"}', '{"0", "a", "b"}'),
        )

    def test_empty_multiline_literal_gets_first_id(self) -> None:
        template = (
            "class Fixture:\n"
            f"    def {self.ENABLED}(self) -> None:\n"
            "        self.assertEqual(\n"
            "            set(),\n"
            "            {\n"
            "            },\n"
            "        )\n"
        )
        new = cg.guard_add_id(template, self.ENABLED, "core-1")
        self.assertIn('                "core-1",', new)
        self.assertEqual(cg.guard_add_id(new, self.ENABLED, "core-1"), new)
        # Вставка компилируется как Python.
        compile(new, "<fixture>", "exec")

    def test_existing_id_is_noop(self) -> None:
        text = guard_text({"core-1"}, {"core-1"})
        self.assertEqual(cg.guard_add_id(text, self.ID, "core-1"), text)

    def test_comment_inside_literal_does_not_break_balance(self) -> None:
        text = (
            f"    def {self.ID}(self) -> None:\n"
            "        self.assertEqual(\n"
            "            set(POLICIES),\n"
            "            {\n"
            '                "core-1",  # wave P2 { "fake-id",\n'
            "            },\n"
            "        )\n"
        )
        before = cg.GuardTest(self.write("g1.py", text))
        self.assertEqual(before.literal_ids(self.ID), {"core-1"})
        new = cg.guard_add_id(text, self.ID, "core-2")
        after = cg.GuardTest(self.write("g2.py", new))
        self.assertEqual(after.literal_ids(self.ID), {"core-1", "core-2"})

    def test_missing_or_ambiguous_literal_refuses(self) -> None:
        with self.assertRaises(cg.ChannelGenError):
            cg.guard_add_id("def other_test(self) -> None:\n    pass\n", self.ID, "x")
        with self.assertRaises(cg.ChannelGenError):
            cg.guard_add_id(f"def {self.ID}(self) -> None:\n    pass\n", self.ID, "x")
        # Два непустых set-литерала с равным числом id: выбор «последнего» был
        # бы догадкой, поэтому отказ (§5.4 п.5).
        ambiguous = (
            f"    def {self.ID}(self) -> None:\n"
            "        self.assertEqual(\n"
            "            set(POLICIES),\n"
            "            {\n"
            '                "a",\n'
            "            },\n"
            "        )\n"
            "        self.assertEqual(\n"
            "            other,\n"
            "            {\n"
            '                "b",\n'
            "            },\n"
            "        )\n"
        )
        with self.assertRaises(cg.ChannelGenError):
            cg.guard_add_id(ambiguous, self.ID, "new-id")

    def test_empty_inline_literal_refuses(self) -> None:
        # Пустой inline ``{}``: наивный сплайс дал бы ``{"new-id")`` — битый
        # Python; отказ до вставки.
        text = f"    def {self.ID}(self) -> None:\n        self.assertEqual(x, {{}})\n"
        with self.assertRaises(cg.ChannelGenError):
            cg.guard_add_id(text, self.ID, "new-id")

    def test_set_assert_flips_and_ignores_missing(self) -> None:
        text = guard_with_asserts({"core-1"}, {"core-1"}, {"core-1": False})
        flipped = cg.guard_set_assert(text, "core-1", True)
        self.assertIn("self.assertTrue(POLICIES[\"core-1\"].enabled)", flipped)
        self.assertNotIn("self.assertFalse(POLICIES[\"core-1\"].enabled)", flipped)
        self.assertEqual(cg.guard_set_assert(text, "core-1", False), text)
        self.assertEqual(cg.guard_set_assert(text, "core-404", True), text)

    def test_count_asserts_bump_with_channels(self) -> None:
        text = (
            "        self.assertEqual(len(POLICIES), 247)\n"
            "        self.assertEqual(\n"
            "            sum(1 for policy in POLICIES.values() if policy.enabled),\n"
            "            28,\n"
            "        )\n"
        )
        bumped = cg.guard_bump_counts(text, 1, 1)
        self.assertIn("len(POLICIES), 248)", bumped)
        self.assertIn("if policy.enabled),\n            29,", bumped)
        self.assertEqual(cg.guard_bump_counts(text, 0, 0), text)
        # Фикстуры без счётчиков не меняются.
        plain = guard_text({"core-1"}, {"core-1"})
        self.assertEqual(cg.guard_bump_counts(plain, 2, 2), plain)


class AddTest(ChannelGenCase):
    """§7.2 тесты 4–12: add/guard/идемпотентность/отказ при drift."""

    FILES = [
        "publish/run.py",
        "scripts/harness_edit.py",
        "scripts/premerge_gate.py",
        "scripts/review_stream_dispatch.py",
        "tests/test_review_stream_dispatch.py",
    ]

    def setup_gen(self, gh: FakeGH, *, manifest: str, guard: str, **kwargs) -> tuple:
        manifest_path = self.write("manual-dev-channels.yml", manifest)
        guard_path = self.write("test_guard.py", guard)
        gen = cg.ChannelGen(
            cg.ApiCache(gh),
            cg.PolicyManifest(manifest_path),
            cg.GuardTest(guard_path),
            **kwargs,
        )
        return gen, manifest_path, guard_path

    def test_add_renders_exact_block(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(
            channel_yaml("core-1", pr=1, enabled=False, head_ref="feat/pr-1", paths=["src/a.py"])
        )
        gen, manifest_path, guard_path = self.setup_gen(
            gh, manifest=manifest, guard=guard_text({"core-1"}, set())
        )
        sha = "6" * 40
        route_pr(
            gh,
            CORE,
            pull(309, head_ref="feat/meta-review-stream-dispatch", head_sha=sha, mergeable_state="blocked"),
            files=self.FILES,
        )
        outcome = gen.add(CORE, [309], write=True)
        self.assertFalse(outcome.refused)
        self.assertTrue(outcome.changed)
        today = datetime.date.today().isoformat()
        comment = cg.wrap_comment_segments(
            [
                f"Verified head {sha}",
                "native test=success",
                "mergeable_state=blocked",
                f"added {today} for {CORE}#309",
                "Verified head is audit only: the trusted merger re-checks "
                "the live exact head before dispatch",
            ]
        )
        for line in comment:
            self.assertLessEqual(len(line), 100)
        block = "\n".join(
            [
                "  core-309:",
                *comment,
                "    enabled: true",
                f"    repository: {CORE}",
                "    base_ref: main",
                "    head_ref: feat/meta-review-stream-dispatch",
                "    pr: 309",
                "    native_checks: [test]",
                "    issue: null",
                "    issue_repo: null",
                "    allowed_paths:",
                *(f"      - {path}" for path in self.FILES),
            ]
        )
        expected = manifest.rstrip("\n") + "\n\n" + block + "\n"
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), expected)

    def test_add_updates_id_and_enabled_guards(self) -> None:
        gh = FakeGH()
        gen, manifest_path, guard_path = self.setup_gen(
            gh,
            manifest=manifest_text(channel_yaml("core-1", pr=1, enabled=False)),
            guard=guard_text({"core-1"}, set()),
        )
        route_pr(gh, CORE, pull(309, head_ref="feat/pr-309"))
        outcome = gen.add(CORE, [309], write=True)
        self.assertFalse(outcome.refused)
        guard_after = cg.GuardTest(guard_path)
        self.assertEqual(
            guard_after.literal_ids(cg.ID_GUARD_TEST), {"core-1", "core-309"}
        )
        self.assertEqual(
            guard_after.literal_ids(cg.ENABLED_GUARD_TEST), {"core-309"}
        )
        policies = cg.PolicyManifest(manifest_path).policies()
        self.assertTrue(policies["core-309"].enabled)

    def test_add_updates_assert_true_if_present(self) -> None:
        gh = FakeGH()
        gen, _, guard_path = self.setup_gen(
            gh,
            manifest=manifest_text(channel_yaml("core-1", pr=1, enabled=False)),
            guard=guard_with_asserts({"core-1"}, set(), {"core-309": False}),
        )
        route_pr(gh, CORE, pull(309, head_ref="feat/pr-309"))
        gen.add(CORE, [309], write=True)
        text = guard_path.read_text(encoding="utf-8")
        self.assertIn('self.assertTrue(POLICIES["core-309"].enabled)', text)
        self.assertNotIn('self.assertFalse(POLICIES["core-309"].enabled)', text)

    def test_add_is_idempotent(self) -> None:
        gh = FakeGH()
        gen, manifest_path, guard_path = self.setup_gen(
            gh,
            manifest=manifest_text(channel_yaml("core-1", pr=1, enabled=False)),
            guard=guard_text({"core-1"}, set()),
        )
        route_pr(gh, CORE, pull(309, head_ref="feat/pr-309"))
        first = gen.add(CORE, [309], write=True)
        self.assertTrue(first.changed)
        after_first = (
            manifest_path.read_bytes(),
            guard_path.read_bytes(),
        )
        second = gen.add(CORE, [309], write=True)
        self.assertFalse(second.refused)
        self.assertFalse(second.changed)
        self.assertEqual(second.actions[0].action, "noop")
        self.assertEqual(
            (manifest_path.read_bytes(), guard_path.read_bytes()), after_first
        )

    def test_add_refuses_merged_or_closed(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        gen, manifest_path, guard_path = self.setup_gen(
            gh, manifest=manifest, guard=guard_text({"core-1"}, set())
        )
        route_pr(
            gh,
            CORE,
            pull(20, state="closed", merged_at="2026-12-18T04:10:07Z"),
        )
        route_pr(gh, CORE, pull(21, state="closed"))
        outcome = gen.add(CORE, [20, 21])
        self.assertTrue(outcome.refused)
        self.assertEqual(
            [action.pr for action in outcome.actions if action.action == "refused"],
            [20, 21],
        )
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)
        # Exit code отказа — 1 (файлы не меняются).
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(cg, "_make_gh", return_value=gh),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cg.main(
                [
                    "add",
                    "--repo",
                    CORE,
                    "--pr",
                    "20",
                    "--manifest",
                    str(manifest_path),
                    "--test",
                    str(guard_path),
                ]
            )
        self.assertEqual(code, 1)
        self.assertIn("refused", stdout.getvalue())

    def test_add_refuses_head_drift_before_write(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        gen, manifest_path, guard_path = self.setup_gen(
            gh, manifest=manifest, guard=guard_text({"core-1"}, set())
        )
        calls = {"n": 0}

        def drifting_pull(query, path):
            calls["n"] += 1
            if calls["n"] == 1:
                return pull(309, head_ref="feat/pr-309", head_sha="a" * 40)
            return pull(309, head_ref="feat/pr-309", head_sha="b" * 40)

        gh.route(f"/repos/{CORE}/pulls/309", drifting_pull)
        gh.route(
            f"/repos/{CORE}/pulls/309/files", file_entries("src/a.py")
        )
        gh.route(
            f"/repos/{CORE}/commits/{'a' * 40}/check-runs",
            check_runs(test="success"),
        )
        gh.route(
            f"/repos/{CORE}/commits/{'b' * 40}/check-runs",
            check_runs(test="success"),
        )
        with self.assertRaises(cg.ChannelGenError) as ctx:
            gen.add(CORE, [309], write=True)
        self.assertIn("TOCTOU", str(ctx.exception))
        self.assertIn("head_sha", str(ctx.exception))
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)

    def test_add_refuses_files_api_mismatch(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(
            channel_yaml(
                "core-10", pr=10, head_ref="feat/pr-10", paths=["src/a.py"]
            )
        )
        gen, manifest_path, guard_path = self.setup_gen(
            gh,
            manifest=manifest,
            guard=guard_text({"core-10"}, {"core-10"}),
        )
        route_pr(
            gh,
            CORE,
            pull(10, head_ref="feat/pr-10"),
            files=["src/a.py", "src/b.py"],
        )
        outcome = gen.add(CORE, [10])
        self.assertTrue(outcome.refused)
        self.assertIn("allowed_paths drift", outcome.actions[0].detail)
        self.assertIn("src/b.py", outcome.actions[0].detail)
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)

    def test_add_batch_is_all_or_nothing(self) -> None:
        """write=True: отказ посреди батча не оставляет ни одного блока."""
        gh = FakeGH()
        manifest = manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        gen, manifest_path, guard_path = self.setup_gen(
            gh, manifest=manifest, guard=guard_text({"core-1"}, set())
        )
        # Второй PR батча дублирует head_ref первого → отказ посреди батча
        # уже после того, как первый блок признан свежим.
        route_pr(gh, CORE, pull(30, head_ref="feat/shared"))
        route_pr(gh, CORE, pull(31, head_ref="feat/shared"))
        before_manifest = manifest_path.read_bytes()
        before_guard = guard_path.read_bytes()
        outcome = gen.add(CORE, [30, 31], write=True)
        self.assertTrue(outcome.refused)
        self.assertFalse(outcome.changed)
        self.assertEqual(
            [action.action for action in outcome.actions], ["append", "refused"]
        )
        # All-or-nothing на реальном пути записи: файл байт-в-байт прежний,
        # ни один блок (в том числе первый) не записан.
        self.assertEqual(manifest_path.read_bytes(), before_manifest)
        self.assertEqual(guard_path.read_bytes(), before_guard)
        # Успешный батч пишет оба блока.
        route_pr(gh, CORE, pull(40, head_ref="feat/pr-40"))
        route_pr(gh, CORE, pull(41, head_ref="feat/pr-41"))
        outcome = gen.add(CORE, [40, 41], write=True)
        self.assertFalse(outcome.refused)
        self.assertTrue(outcome.changed)
        self.assertEqual(
            [action.action for action in outcome.actions], ["append", "append"]
        )
        after = cg.PolicyManifest(manifest_path)
        self.assertEqual(after.raw_ids(), ["core-1", "core-40", "core-41"])
        policies = mdm.load_policy(manifest_path)
        self.assertEqual(policies["core-40"].head_ref, "feat/pr-40")
        self.assertEqual(policies["core-41"].head_ref, "feat/pr-41")
        guard_after = cg.GuardTest(guard_path)
        self.assertEqual(
            guard_after.literal_ids(cg.ID_GUARD_TEST),
            {"core-1", "core-40", "core-41"},
        )
        self.assertEqual(
            guard_after.literal_ids(cg.ENABLED_GUARD_TEST),
            {"core-40", "core-41"},
        )

    def test_add_requires_channel_keys(self) -> None:
        gh = FakeGH()
        gen, manifest_path, _ = self.setup_gen(
            gh,
            manifest=manifest_text(channel_yaml("core-1", pr=1, enabled=False)),
            guard=guard_text({"core-1"}, set()),
        )
        route_pr(gh, CORE, pull(309, head_ref="feat/pr-309"))
        gen.add(CORE, [309], write=True)
        policies = cg.PolicyManifest(manifest_path).policies()
        policy = policies["core-309"]
        self.assertEqual(
            {field.name for field in dataclasses.fields(policy)},
            set(mdm.CHANNEL_KEYS) | {"channel_id"},
        )
        # В блоке ровно 9 полей и нет неизвестных.
        block_lines = cg.PolicyManifest(manifest_path).block("core-309")
        fields = [
            line.split(":")[0].strip()
            for line in manifest_path.read_text(encoding="utf-8").splitlines()[
                block_lines.start : block_lines.end
            ]
            if re.match(r"^    [a-z_]+:", line)
        ]
        self.assertEqual(set(fields), set(mdm.CHANNEL_KEYS))
        self.assertEqual(len(fields), len(mdm.CHANNEL_KEYS))

    def test_add_dry_run_writes_nothing(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        guard = guard_text({"core-1"}, set())
        gen, manifest_path, guard_path = self.setup_gen(gh, manifest=manifest, guard=guard)
        route_pr(gh, CORE, pull(309, head_ref="feat/pr-309"))
        outcome = gen.add(CORE, [309], write=False)
        self.assertTrue(outcome.changed)
        self.assertFalse(outcome.refused)
        self.assertIn("+  core-309:", outcome.manifest_diff)
        self.assertIn("+                \"core-309\",", outcome.guard_diff)
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)
        self.assertEqual(guard_path.read_text(encoding="utf-8"), guard)
        # main() без --write: exit 0, файлы не тронуты.
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(cg, "_make_gh", return_value=gh),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cg.main(
                [
                    "add",
                    "--repo",
                    CORE,
                    "--pr",
                    "309",
                    "--manifest",
                    str(manifest_path),
                    "--test",
                    str(guard_path),
                ]
            )
        self.assertEqual(code, 0)
        self.assertIn("dry-run", stdout.getvalue())
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)

    def test_add_requires_live_api(self) -> None:
        gh = FakeGH()
        gen, manifest_path, guard_path = self.setup_gen(
            gh,
            manifest=manifest_text(channel_yaml("core-1", pr=1, enabled=False)),
            guard=guard_text({"core-1"}, set()),
        )
        offline = cg.ChannelGen(
            None,
            cg.PolicyManifest(manifest_path),
            cg.GuardTest(guard_path),
        )
        with self.assertRaises(cg.ChannelGenError):
            offline.add(CORE, [1])
        stderr = io.StringIO()
        with (
            mock.patch.object(cg, "_make_gh", return_value=gh),
            contextlib.redirect_stderr(stderr),
        ):
            code = cg.main(
                [
                    "add",
                    "--offline",
                    "--repo",
                    CORE,
                    "--pr",
                    "1",
                    "--manifest",
                    str(manifest_path),
                    "--test",
                    str(guard_path),
                ]
            )
        self.assertEqual(code, 2)

    def test_add_requires_guard_file(self) -> None:
        gh = FakeGH()
        manifest_path = self.write(
            "manual-dev-channels.yml",
            manifest_text(channel_yaml("core-1", pr=1, enabled=False)),
        )
        gen = cg.ChannelGen(
            cg.ApiCache(gh),
            cg.PolicyManifest(manifest_path),
            cg.GuardTest(self.dir / "missing-guard.py"),
        )
        route_pr(gh, CORE, pull(309, head_ref="feat/pr-309"))
        with self.assertRaises(cg.ChannelGenError) as ctx:
            gen.add(CORE, [309])
        self.assertIn("guard", str(ctx.exception))

    def test_add_refuses_enabled_head_ref_holder(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(
            channel_yaml("core-5", pr=5, head_ref="feat/shared", paths=["src/a.py"])
        )
        gen, manifest_path, _ = self.setup_gen(
            gh, manifest=manifest, guard=guard_text({"core-5"}, {"core-5"})
        )
        route_pr(gh, CORE, pull(6, head_ref="feat/shared"))
        outcome = gen.add(CORE, [6])
        self.assertTrue(outcome.refused)
        self.assertIn("core-5", outcome.actions[0].detail)
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)

    def test_add_dedupes_repeated_pr(self) -> None:
        gh = FakeGH()
        gen, manifest_path, _ = self.setup_gen(
            gh,
            manifest=manifest_text(channel_yaml("core-1", pr=1, enabled=False)),
            guard=guard_text({"core-1"}, set()),
        )
        route_pr(gh, CORE, pull(30, head_ref="feat/pr-30"))
        outcome = gen.add(CORE, [30, 30], write=True)
        self.assertFalse(outcome.refused)
        self.assertTrue(outcome.changed)
        self.assertEqual([action.action for action in outcome.actions], ["append"])
        after = cg.PolicyManifest(manifest_path)
        self.assertEqual(after.raw_ids().count("core-30"), 1)
        self.assertEqual(
            list(cg.PolicyManifest(manifest_path).policies()), ["core-1", "core-30"]
        )

    def test_add_batch_refuses_shared_head_ref(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        gen, manifest_path, _ = self.setup_gen(
            gh, manifest=manifest, guard=guard_text({"core-1"}, set())
        )
        route_pr(gh, CORE, pull(30, head_ref="feat/shared"))
        route_pr(gh, CORE, pull(31, head_ref="feat/shared"))
        outcome = gen.add(CORE, [30, 31])
        self.assertTrue(outcome.refused)
        refused = [action for action in outcome.actions if action.action == "refused"]
        self.assertEqual([action.pr for action in refused], [31])
        self.assertIn("duplicate-head", refused[0].detail)
        self.assertIn("core-30", refused[0].detail)
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)
        # --allow-reused-head-ref не разрешает дубль внутри одного батча:
        # оба блока свежие и enabled.
        allowed = gen.add(CORE, [30, 31], allow_reused_head_ref=True)
        self.assertTrue(allowed.refused)
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)

    def test_add_allow_reused_head_ref_only_for_disabled_records(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(
            channel_yaml(
                "core-5",
                pr=5,
                enabled=False,
                head_ref="feat/shared",
                paths=["src/a.py"],
            )
        )
        gen, manifest_path, _ = self.setup_gen(
            gh, manifest=manifest, guard=guard_text({"core-5"}, set())
        )
        route_pr(gh, CORE, pull(6, head_ref="feat/shared"))
        refused = gen.add(CORE, [6])
        self.assertTrue(refused.refused)
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)
        outcome = gen.add(CORE, [6], allow_reused_head_ref=True, write=True)
        self.assertFalse(outcome.refused)
        self.assertIn("  core-6:", manifest_path.read_text(encoding="utf-8"))
        # enabled-держатель не разрешается флагом.
        gh2 = FakeGH()
        manifest2 = manifest_text(
            channel_yaml("core-7", pr=7, head_ref="feat/enabled", paths=["src/a.py"])
        )
        gen2, manifest_path2, _ = self.setup_gen(
            gh2, manifest=manifest2, guard=guard_text({"core-7"}, {"core-7"})
        )
        route_pr(gh2, CORE, pull(8, head_ref="feat/enabled"))
        enabled = gen2.add(CORE, [8], allow_reused_head_ref=True)
        self.assertTrue(enabled.refused)
        self.assertEqual(manifest_path2.read_text(encoding="utf-8"), manifest2)

    def test_add_refuses_empty_files_api(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        gen, manifest_path, _ = self.setup_gen(
            gh, manifest=manifest, guard=guard_text({"core-1"}, set())
        )
        pr = pull(30, head_ref="feat/pr-30")
        gh.route(f"/repos/{CORE}/pulls/30", pr)
        gh.route(f"/repos/{CORE}/pulls/30/files", [])
        gh.route(
            f"/repos/{CORE}/commits/{pr['head']['sha']}/check-runs",
            check_runs(test="success"),
        )
        outcome = gen.add(CORE, [30])
        self.assertTrue(outcome.refused)
        self.assertIn("Files API", outcome.actions[0].detail)
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)

    def test_add_channel_id_override_duplicate_is_fail_closed(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        gen, manifest_path, _ = self.setup_gen(
            gh,
            manifest=manifest,
            guard=guard_text({"core-1"}, set()),
            channel_id_override="custom",
        )
        route_pr(gh, CORE, pull(30, head_ref="feat/pr-30"))
        route_pr(gh, CORE, pull(31, head_ref="feat/pr-31"))
        with self.assertRaises(cg.ChannelGenError) as ctx:
            gen.add(CORE, [30, 31])
        self.assertIn("E-DUP-ID", str(ctx.exception))
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)

    def test_add_superseded_id_appends_suffixed_channel_for_drifted(self) -> None:
        # Дрейф allowed_paths у enabled-канала: старая запись остаётся как
        # audit (I6), новый канал с суффиксом id получает точные live-пути.
        gh = FakeGH()
        manifest = manifest_text(
            channel_yaml(
                "core-10", pr=10, head_ref="feat/pr-10", paths=["src/a.py"]
            )
        )
        gen, manifest_path, guard_path = self.setup_gen(
            gh,
            manifest=manifest,
            guard=guard_text({"core-10"}, {"core-10"}),
        )
        route_pr(
            gh,
            CORE,
            pull(10, head_ref="feat/pr-10"),
            files=["src/a.py", "src/b.py"],
        )
        outcome = gen.add(CORE, [10], write=True, superseded_id="core-10b")
        self.assertFalse(outcome.refused, outcome.actions)
        self.assertTrue(outcome.changed)
        self.assertEqual(
            [(a.action, a.channel) for a in outcome.actions],
            [("append", "core-10b")],
        )
        final = cg.PolicyManifest(manifest_path)
        self.assertEqual(final.raw_ids(), ["core-10", "core-10b"])
        policies = mdm.load_policy(manifest_path)
        self.assertEqual(policies["core-10"].allowed_paths, ("src/a.py",))
        self.assertEqual(
            policies["core-10b"].allowed_paths, ("src/a.py", "src/b.py")
        )
        self.assertEqual(policies["core-10b"].head_ref, "feat/pr-10")
        self.assertEqual(policies["core-10b"].pr, 10)
        self.assertTrue(policies["core-10b"].enabled)
        guard_after = cg.GuardTest(guard_path)
        self.assertEqual(
            guard_after.literal_ids(cg.ID_GUARD_TEST), {"core-10", "core-10b"}
        )
        self.assertEqual(
            guard_after.literal_ids(cg.ENABLED_GUARD_TEST), {"core-10", "core-10b"}
        )
        # Offline strict gate: пара каналов одного PR с разными наборами
        # путей -- advisory W-DUP (не E-DUP), strict exit 0.
        check = cg.ChannelGen(
            None,
            cg.PolicyManifest(manifest_path),
            cg.GuardTest(guard_path),
        ).check(offline=True, strict=True, require_guard=True)
        codes = [finding.code for finding in check.findings]
        self.assertIn("W-DUP-PR", codes)
        self.assertIn("W-DUP-HEAD", codes)
        self.assertNotIn("E-DUP-PR", codes)
        self.assertNotIn("E-DUP-HEAD", codes)
        self.assertEqual(check.exit_code(), 0)
        # Повторный superseded-add идемпотентен (noop, не отказ).
        again = gen.add(CORE, [10], write=True, superseded_id="core-10b")
        self.assertFalse(again.refused, again.actions)
        self.assertFalse(again.changed)
        self.assertEqual(again.actions[0].action, "noop")

    def test_add_superseded_id_refuses_when_live_paths_already_covered(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(
            channel_yaml(
                "core-10", pr=10, head_ref="feat/pr-10", paths=["src/a.py"]
            ),
            channel_yaml(
                "core-10b",
                pr=10,
                head_ref="feat/pr-10",
                paths=["src/a.py", "src/b.py"],
            ),
        )
        gen, manifest_path, _ = self.setup_gen(
            gh,
            manifest=manifest,
            guard=guard_text({"core-10", "core-10b"}, {"core-10", "core-10b"}),
        )
        route_pr(
            gh,
            CORE,
            pull(10, head_ref="feat/pr-10"),
            files=["src/a.py", "src/b.py"],
        )
        outcome = gen.add(CORE, [10], superseded_id="core-10c")
        self.assertTrue(outcome.refused)
        self.assertIn("already covered", outcome.actions[0].detail)
        self.assertIn("core-10b", outcome.actions[0].detail)
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)

    def test_add_superseded_id_refuses_when_pr_not_merge_ready(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(
            channel_yaml(
                "core-10", pr=10, head_ref="feat/pr-10", paths=["src/a.py"]
            )
        )
        gen, manifest_path, _ = self.setup_gen(
            gh,
            manifest=manifest,
            guard=guard_text({"core-10"}, {"core-10"}),
        )
        route_pr(
            gh,
            CORE,
            pull(10, head_ref="feat/pr-10", draft=True),
            files=["src/a.py", "src/b.py"],
        )
        outcome = gen.add(CORE, [10], superseded_id="core-10b")
        self.assertTrue(outcome.refused)
        self.assertIn("verdict=draft", outcome.actions[0].detail)
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)

    def test_add_superseded_id_refuses_id_owned_by_other_pr(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(
            channel_yaml(
                "core-10", pr=10, head_ref="feat/pr-10", paths=["src/a.py"]
            ),
            channel_yaml(
                "core-10b", pr=77, head_ref="feat/other", paths=["src/x.py"]
            ),
        )
        gen, manifest_path, _ = self.setup_gen(
            gh,
            manifest=manifest,
            guard=guard_text({"core-10", "core-10b"}, {"core-10", "core-10b"}),
        )
        route_pr(
            gh,
            CORE,
            pull(10, head_ref="feat/pr-10"),
            files=["src/a.py", "src/b.py"],
        )
        outcome = gen.add(CORE, [10], superseded_id="core-10b")
        self.assertTrue(outcome.refused)
        self.assertIn("already used by", outcome.actions[0].detail)
        self.assertIn("#77", outcome.actions[0].detail)
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)

    def test_add_superseded_id_refuses_when_no_drift(self) -> None:
        # Superseded-id с недрейфовавшим PR (live-пути совпали с базовым
        # каналом): второй канал с тем же набором был бы E-DUP -- отказ,
        # а не тихое добавление.
        gh = FakeGH()
        manifest = manifest_text(
            channel_yaml(
                "core-10", pr=10, head_ref="feat/pr-10", paths=["src/a.py"]
            )
        )
        gen, manifest_path, _ = self.setup_gen(
            gh,
            manifest=manifest,
            guard=guard_text({"core-10"}, {"core-10"}),
        )
        route_pr(
            gh,
            CORE,
            pull(10, head_ref="feat/pr-10"),
            files=["src/a.py"],
        )
        outcome = gen.add(CORE, [10], superseded_id="core-10b")
        self.assertTrue(outcome.refused)
        self.assertIn("no allowed_paths drift", outcome.actions[0].detail)
        self.assertIn("core-10", outcome.actions[0].detail)
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)

        # PR с другим head_ref, чем у записи (переименование ветки): это не
        # дрейф путей, прежний контракт отказа сохраняется.
        gh2 = FakeGH()
        manifest2 = manifest_text(
            channel_yaml(
                "core-10", pr=10, head_ref="feat/old-name", paths=["src/a.py"]
            )
        )
        gen2, manifest_path2, _ = self.setup_gen(
            gh2,
            manifest=manifest2,
            guard=guard_text({"core-10"}, {"core-10"}),
        )
        route_pr(
            gh2,
            CORE,
            pull(10, head_ref="feat/new-name"),
            files=["src/a.py", "src/b.py"],
        )
        outcome2 = gen2.add(CORE, [10], superseded_id="core-10b")
        self.assertTrue(outcome2.refused)
        self.assertIn("no allowed_paths drift", outcome2.actions[0].detail)
        self.assertEqual(manifest_path2.read_text(encoding="utf-8"), manifest2)

    def test_superseded_id_helpers(self) -> None:
        self.assertIn("b", cg.SUPERSEDED_SUFFIXES)
        self.assertEqual(
            cg.next_superseded_channel_id(CORE, 309, {"core-309"}), "core-309b"
        )
        self.assertEqual(
            cg.next_superseded_channel_id(
                CORE, 309, {"core-309", "core-309b"}
            ),
            "core-309c",
        )
        self.assertTrue(cg.is_superseded_channel_id(CORE, 309, "core-309b"))
        self.assertTrue(cg.is_superseded_channel_id(CORE, 309, "core-309bc"))
        self.assertFalse(cg.is_superseded_channel_id(CORE, 309, "core-309"))
        self.assertFalse(cg.is_superseded_channel_id(CORE, 309, "core-3090"))
        self.assertFalse(cg.is_superseded_channel_id(CORE, 309, "core-309-b"))

    def test_add_channel_id_override_collision_with_other_pr_refuses(self) -> None:
        # --channel-id указывает на существующий канал другого PR с тем же
        # head_ref и путями: без сверки (repository, pr) это был бы ложный noop.
        gh = FakeGH()
        manifest = manifest_text(
            channel_yaml("core-309", pr=309, head_ref="feat/shared", paths=["src/a.py"])
        )
        gen, manifest_path, _ = self.setup_gen(
            gh,
            manifest=manifest,
            guard=guard_text({"core-309"}, {"core-309"}),
            channel_id_override="core-309",
        )
        route_pr(gh, CORE, pull(310, head_ref="feat/shared"), files=["src/a.py"])
        outcome = gen.add(CORE, [310])
        self.assertTrue(outcome.refused)
        self.assertIn("core-309", outcome.actions[0].detail)
        self.assertIn("uniqueness", outcome.actions[0].detail)
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)


class SelfTest(ChannelGenCase):
    """§7.2 тесты 18–20: self-канал policy-PR (I5, I9)."""

    def setup_gen(self, gh: FakeGH, *, manifest: str, guard: str, **kwargs) -> tuple:
        manifest_path = self.write("manual-dev-channels.yml", manifest)
        guard_path = self.write("test_guard.py", guard)
        gen = cg.ChannelGen(
            cg.ApiCache(gh),
            cg.PolicyManifest(manifest_path),
            cg.GuardTest(guard_path),
            **kwargs,
        )
        return gen, manifest_path, guard_path

    def test_self_requires_exact_two_files(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        gen, manifest_path, _ = self.setup_gen(
            gh, manifest=manifest, guard=guard_text({"core-1"}, set())
        )
        route_pr(
            gh,
            SELF,
            pull(74, head_ref="feat/channel-gen-pr2"),
            files=["manual-dev-channels.yml", "README.md"],
        )
        outcome = gen.self_channel(74)
        self.assertTrue(outcome.refused)
        self.assertIn("two policy files", outcome.actions[0].detail)
        # Один файл из двух — тоже отказ.
        gh2 = FakeGH()
        gen2, manifest_path2, _ = self.setup_gen(
            gh2, manifest=manifest, guard=guard_text({"core-1"}, set())
        )
        route_pr(
            gh2,
            SELF,
            pull(74, head_ref="feat/channel-gen-pr2"),
            files=["manual-dev-channels.yml"],
        )
        self.assertTrue(gen2.self_channel(74).refused)
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)
        self.assertEqual(manifest_path2.read_text(encoding="utf-8"), manifest)

    def test_self_head_ref_is_branch(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        gen, manifest_path, guard_path = self.setup_gen(
            gh, manifest=manifest, guard=guard_text({"core-1"}, set())
        )
        sha = "7" * 40
        route_pr(
            gh,
            SELF,
            pull(74, head_ref="feat/channel-gen-pr2", head_sha=sha),
            files=POLICY_FILES,
        )
        mismatch = gen.self_channel(74, branch="feat/other")
        self.assertTrue(mismatch.refused)
        self.assertIn("head.ref", mismatch.actions[0].detail)
        outcome = gen.self_channel(74, branch="feat/channel-gen-pr2", write=True)
        self.assertFalse(outcome.refused)
        self.assertEqual(outcome.actions[0].action, "append")
        text = manifest_path.read_text(encoding="utf-8")
        self.assertIn("  fah-manage-settings-74:", text)
        self.assertIn("    head_ref: feat/channel-gen-pr2", text)
        self.assertIn("      - manual-dev-channels.yml", text)
        self.assertIn("      - tests/test_manual_dev_merge.py", text)
        # Self-аудит не утверждает head/native/mergeable (снимок до коммита
        # всегда про предыдущий head): merger перепроверяет их live.
        self.assertNotIn("Verified head", text)
        self.assertNotIn("native test=", text)
        self.assertNotIn("mergeable_state=", text)
        for line in cg.self_audit_comment_lines(
            pr=74, branch="feat/channel-gen-pr2"
        ):
            self.assertIn(line, text)
        guard_after = cg.GuardTest(guard_path)
        self.assertIn(
            "fah-manage-settings-74",
            guard_after.literal_ids(cg.ID_GUARD_TEST),
        )
        self.assertIn(
            "fah-manage-settings-74",
            guard_after.literal_ids(cg.ENABLED_GUARD_TEST),
        )
        # Напоминание про dispatch с workflow-ref = ветка PR; генератор не диспатчит.
        self.assertIn("--ref feat/channel-gen-pr2", outcome.reminder)
        self.assertIn("не диспатчит", outcome.reminder)

    def test_self_idempotent_and_updates_comment(self) -> None:
        old_sha = "a" * 40
        new_sha = "b" * 40
        manifest = manifest_text(
            channel_yaml(
                "fah-manage-settings-74",
                repo=SELF,
                pr=74,
                head_ref="feat/channel-gen-pr2",
                comments=(
                    "Self-channel for PR #74 (PR2); head advances with each push;",
                    f"Verified head {old_sha}; native test=success;",
                ),
                paths=POLICY_FILES,
            )
        )
        ids = {"core-1", "fah-manage-settings-74"}
        gh = FakeGH()
        gen, manifest_path, guard_path = self.setup_gen(
            gh, manifest=manifest, guard=guard_text(ids, {"fah-manage-settings-74"})
        )
        route_pr(
            gh,
            SELF,
            pull(74, head_ref="feat/channel-gen-pr2", head_sha=new_sha),
            files=POLICY_FILES,
        )
        outcome = gen.self_channel(74, write=True)
        self.assertFalse(outcome.refused)
        self.assertEqual(outcome.actions[0].action, "update-comment")
        text = manifest_path.read_text(encoding="utf-8")
        self.assertNotIn("Verified head", text)
        self.assertNotIn(f"native test=", text)
        self.assertNotIn("mergeable_state=", text)
        for line in cg.self_audit_comment_lines(
            pr=74, branch="feat/channel-gen-pr2"
        ):
            self.assertIn(line, text)
        self.assertIn("Self-channel for PR #74 (PR2)", text)
        self.assertEqual(cg.PolicyManifest(manifest_path).raw_ids().count("fah-manage-settings-74"), 1)
        # Повторный запуск на том же head — no-op, файлы байт-в-байт.
        snapshot = (manifest_path.read_bytes(), guard_path.read_bytes())
        second = gen.self_channel(74)
        self.assertFalse(second.refused)
        self.assertFalse(second.changed)
        self.assertEqual(second.actions[0].action, "noop")
        self.assertEqual(
            (manifest_path.read_bytes(), guard_path.read_bytes()), snapshot
        )
        # Изменился только аудит-комментарий: ровно одна старая строка
        # (Verified head с прежним head) заменена неавторитетными строками.
        removed = [
            line[1:]
            for line in outcome.manifest_diff.splitlines()
            if line.startswith("-") and not line.startswith("---")
        ]
        added = [
            line[1:]
            for line in outcome.manifest_diff.splitlines()
            if line.startswith("+") and not line.startswith("+++")
        ]
        self.assertEqual(len(removed), 1)
        self.assertIn(f"Verified head {old_sha}", removed[0])
        self.assertEqual(
            added,
            cg.self_audit_comment_lines(pr=74, branch="feat/channel-gen-pr2"),
        )

    def test_self_write_upgrades_real_three_line_audit(self) -> None:
        # Регресс: старый аудит реального формата занимает 3 строки, новый —
        # 2; post-write guard не должен считать это потерей комментариев.
        old = cg.audit_comment_lines(
            head_sha="a" * 40,
            native_checks=("test",),
            native={"test": "success"},
            mergeable_state="unstable",
            repo=SELF,
            pr=74,
        )
        self.assertEqual(len(old), 3)
        manifest = manifest_text(
            channel_yaml(
                "fah-manage-settings-74",
                repo=SELF,
                pr=74,
                head_ref="feat/channel-gen-pr2",
                comments=tuple(line[len("    # ") :] for line in old),
                paths=POLICY_FILES,
            )
        )
        ids = {"fah-manage-settings-74"}
        gh = FakeGH()
        gen, manifest_path, _ = self.setup_gen(
            gh, manifest=manifest, guard=guard_text(ids, ids)
        )
        route_pr(
            gh,
            SELF,
            pull(74, head_ref="feat/channel-gen-pr2", head_sha="b" * 40),
            files=POLICY_FILES,
        )
        outcome = gen.self_channel(74, write=True)
        self.assertFalse(outcome.refused)
        self.assertEqual(outcome.actions[0].action, "update-comment")
        text = manifest_path.read_text(encoding="utf-8")
        self.assertNotIn("Verified head", text)
        for line in cg.self_audit_comment_lines(
            pr=74, branch="feat/channel-gen-pr2"
        ):
            self.assertIn(line, text)

    def test_self_refuses_closed_stacked_and_head_drift(self) -> None:
        manifest = manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        guard = guard_text({"core-1"}, set())
        # closed PR
        gh = FakeGH()
        gen, manifest_path, _ = self.setup_gen(gh, manifest=manifest, guard=guard)
        route_pr(
            gh,
            SELF,
            pull(80, state="closed", merged_at="2026-12-18T04:10:07Z"),
            files=POLICY_FILES,
        )
        self.assertTrue(gen.self_channel(80).refused)
        # stacked PR
        gh2 = FakeGH()
        gen2, manifest_path2, _ = self.setup_gen(gh2, manifest=manifest, guard=guard)
        route_pr(
            gh2,
            SELF,
            pull(80, base_ref="feat/parent"),
            files=POLICY_FILES,
        )
        outcome = gen2.self_channel(80)
        self.assertTrue(outcome.refused)
        self.assertIn("retarget", outcome.actions[0].detail)
        # head_ref записи ≠ live ветке → отказ без --update-branch
        gh3 = FakeGH()
        gen3, manifest_path3, _ = self.setup_gen(gh3, manifest=manifest, guard=guard)
        route_pr(
            gh3,
            SELF,
            pull(74, head_ref="feat/renamed"),
            files=POLICY_FILES,
        )
        base_block = manifest_text(
            channel_yaml(
                "fah-manage-settings-74",
                repo=SELF,
                pr=74,
                head_ref="feat/old-branch",
                paths=POLICY_FILES,
            )
        )
        gen4, manifest_path4, _ = self.setup_gen(
            gh3, manifest=base_block, guard=guard_text({"fah-manage-settings-74"}, set())
        )
        refused = gen4.self_channel(74)
        self.assertTrue(refused.refused)
        self.assertIn("--update-branch", refused.actions[0].detail)
        self.assertEqual(manifest_path4.read_text(encoding="utf-8"), base_block)

    def test_self_refuses_duplicate_repo_pr_or_head(self) -> None:
        # Другой канал уже покрывает тот же repo+PR (id не совпадает).
        gh = FakeGH()
        manifest = manifest_text(
            channel_yaml(
                "legacy-74", repo=SELF, pr=74, head_ref="feat/old", paths=POLICY_FILES
            )
        )
        gen, manifest_path, _ = self.setup_gen(
            gh, manifest=manifest, guard=guard_text({"legacy-74"}, set())
        )
        route_pr(
            gh, SELF, pull(74, head_ref="feat/channel-gen-pr2"), files=POLICY_FILES
        )
        outcome = gen.self_channel(74)
        self.assertTrue(outcome.refused)
        self.assertIn("legacy-74", outcome.actions[0].detail)
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)
        # Другой канал уже занимает head_ref в том же репо.
        gh2 = FakeGH()
        manifest2 = manifest_text(
            channel_yaml(
                "other-99", repo=SELF, pr=99, head_ref="feat/channel-gen-pr2"
            )
        )
        gen2, manifest_path2, _ = self.setup_gen(
            gh2, manifest=manifest2, guard=guard_text({"other-99"}, set())
        )
        route_pr(
            gh2, SELF, pull(74, head_ref="feat/channel-gen-pr2"), files=POLICY_FILES
        )
        outcome2 = gen2.self_channel(74)
        self.assertTrue(outcome2.refused)
        self.assertIn("head_ref", outcome2.actions[0].detail)
        self.assertIn("other-99", outcome2.actions[0].detail)
        self.assertEqual(manifest_path2.read_text(encoding="utf-8"), manifest2)

    def test_self_refuses_null_allowed_paths(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(
            channel_yaml(
                "fah-manage-settings-74",
                repo=SELF,
                pr=74,
                head_ref="feat/channel-gen-pr2",
                paths=None,
            )
        )
        gen, manifest_path, _ = self.setup_gen(
            gh,
            manifest=manifest,
            guard=guard_text({"fah-manage-settings-74"}, {"fah-manage-settings-74"}),
        )
        route_pr(
            gh, SELF, pull(74, head_ref="feat/channel-gen-pr2"), files=POLICY_FILES
        )
        outcome = gen.self_channel(74)
        self.assertTrue(outcome.refused)
        self.assertIn("allowed_paths", outcome.actions[0].detail)
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)


class CleanupTest(ChannelGenCase):
    """§7.2 тесты 13–17: cleanup (I2, I6, I9, I10) + backlog-маркер §5.3."""

    MERGE_SHA = "f" * 40
    MERGED_AT = "2026-12-17T09:40:50Z"
    CLOSED_AT = "2026-12-18T10:00:00Z"

    def setup_gen(self, gh: FakeGH, *, manifest: str, guard: str) -> tuple:
        manifest_path = self.write("manual-dev-channels.yml", manifest)
        guard_path = self.write("test_guard.py", guard)
        gen = cg.ChannelGen(
            cg.ApiCache(gh),
            cg.PolicyManifest(manifest_path),
            cg.GuardTest(guard_path),
        )
        return gen, manifest_path, guard_path

    def fixture(
        self,
        gh: FakeGH,
        *,
        marker: str | None = None,
        extra_guard: str = "",
        asserts: dict[str, bool] | None = None,
    ) -> tuple:
        """core-1 open/enabled, core-2 merged, core-3 closed, core-4 disabled."""
        blocks = (
            channel_yaml("core-1", pr=1, head_ref="feat/one", paths=["src/a.py"]),
            channel_yaml(
                "core-2",
                pr=2,
                head_ref="feat/two",
                paths=["src/b.py"],
                comments=(marker,) if marker else (),
            ),
            channel_yaml("core-3", pr=3, head_ref="feat/three", paths=["src/c.py"]),
            channel_yaml(
                "core-4",
                pr=4,
                enabled=False,
                head_ref="feat/four",
                paths=["src/d.py"],
                comments=("Disabled: PR #4 merged as deadbeef; kept for audit.",),
            ),
        )
        ids = {"core-1", "core-2", "core-3", "core-4"}
        enabled_ids = {"core-1", "core-2", "core-3"}
        if asserts is None:
            guard = guard_text(ids, enabled_ids)
        else:
            guard = guard_with_asserts(ids, enabled_ids, asserts)
        gen, manifest_path, guard_path = self.setup_gen(
            gh, manifest=manifest_text(*blocks), guard=guard + extra_guard
        )
        route_pr(gh, CORE, pull(1, head_ref="feat/one"), files=["src/a.py"])
        route_pr(
            gh,
            CORE,
            pull(
                2,
                head_ref="feat/two",
                state="closed",
                merged_at=self.MERGED_AT,
                closed_at=self.MERGED_AT,
                merge_commit_sha=self.MERGE_SHA,
                mergeable=None,
                mergeable_state=None,
            ),
            files=["src/b.py"],
        )
        route_pr(
            gh,
            CORE,
            pull(
                3,
                head_ref="feat/three",
                state="closed",
                closed_at=self.CLOSED_AT,
                mergeable=None,
                mergeable_state=None,
            ),
            files=["src/c.py"],
        )
        return gen, manifest_path, guard_path

    @staticmethod
    def block_text(manifest_path: Path, channel_id: str) -> str:
        manifest = cg.PolicyManifest(manifest_path)
        block = manifest.block(channel_id)
        return "\n".join(manifest.lines[block.start : block.end])

    def test_cleanup_disables_merged_and_closed(self) -> None:
        """Тест 13: I2, I6, точный audit-комментарий; open не трогается."""
        gh = FakeGH()
        gen, manifest_path, _ = self.fixture(gh)
        open_before = self.block_text(manifest_path, "core-1")
        disabled_before = self.block_text(manifest_path, "core-4")
        outcome = gen.cleanup(write=True)
        actions = {(action.action, action.channel) for action in outcome.actions}
        self.assertIn(("disable", "core-2"), actions)
        self.assertIn(("disable", "core-3"), actions)
        self.assertIn(("open", "core-1"), actions)
        text = manifest_path.read_text(encoding="utf-8")
        self.assertIn(
            f"    # Disabled: PR #2 merged as {self.MERGE_SHA} on 2026-12-17; "
            "kept for audit record.",
            text,
        )
        self.assertIn(
            "    # Disabled: PR #3 closed without merge on 2026-12-18; "
            "kept for audit.",
            text,
        )
        policies = cg.PolicyManifest(manifest_path).policies()
        self.assertFalse(policies["core-2"].enabled)
        self.assertFalse(policies["core-3"].enabled)
        self.assertTrue(policies["core-1"].enabled)
        # I6: open-блок и disabled audit-запись байт-в-байт.
        self.assertEqual(self.block_text(manifest_path, "core-1"), open_before)
        self.assertEqual(self.block_text(manifest_path, "core-4"), disabled_before)

    def test_cleanup_respects_backlog_marker(self) -> None:
        """Тест 14: §5.3; strict делает W-BACKLOG error'ом, без strict — нет."""
        marker = (
            "enabled-on-merged: dispatch pending; owner merge-queue; "
            "since 2026-12-17"
        )
        gh = FakeGH()
        gen, manifest_path, _ = self.fixture(gh, marker=marker)
        outcome = gen.cleanup(write=True)
        self.assertIn(
            ("backlog", "core-2"),
            {(action.action, action.channel) for action in outcome.actions},
        )
        self.assertTrue(cg.PolicyManifest(manifest_path).policies()["core-2"].enabled)
        backlog = [f for f in outcome.findings if f.code == "W-BACKLOG"]
        self.assertEqual([f.channel for f in backlog], ["core-2"])
        self.assertIn("owner merge-queue", backlog[0].detail)
        self.assertIn("since 2026-12-17", backlog[0].detail)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                cg.report_cleanup(
                    outcome, json_output=False, write=True, strict=False
                ),
                0,
            )
            self.assertEqual(
                cg.report_cleanup(
                    outcome, json_output=False, write=True, strict=True
                ),
                1,
            )
        # --allow-backlog работает без маркера.
        gh2 = FakeGH()
        gen2, manifest_path2, _ = self.fixture(gh2)
        outcome2 = gen2.cleanup(allow_backlog=["core-2"], write=True)
        self.assertIn(
            ("backlog", "core-2"),
            {(action.action, action.channel) for action in outcome2.actions},
        )
        self.assertTrue(cg.PolicyManifest(manifest_path2).policies()["core-2"].enabled)
        # Malformed маркер: E, канал не трогается (ни enable, ни disable).
        gh3 = FakeGH()
        gen3, manifest_path3, _ = self.fixture(
            gh3, marker="enabled-on-merged: please keep forever"
        )
        block_before = self.block_text(manifest_path3, "core-2")
        outcome3 = gen3.cleanup(write=True)
        self.assertIn("E-BACKLOG-MARKER", [f.code for f in outcome3.findings])
        self.assertTrue(cg.PolicyManifest(manifest_path3).policies()["core-2"].enabled)
        self.assertEqual(self.block_text(manifest_path3, "core-2"), block_before)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                cg.report_cleanup(
                    outcome3, json_output=False, write=True, strict=False
                ),
                1,
            )

    def test_cleanup_updates_guards(self) -> None:
        """Тест 15: I10; счётчики len/enabled-sum согласованы с манифестом."""
        extra = (
            "\n        self.assertEqual(len(POLICIES), 4)\n"
            "        self.assertEqual(\n"
            "            sum(1 for policy in POLICIES.values() if policy.enabled),\n"
            "            3,\n"
            "        )\n"
        )
        gh = FakeGH()
        gen, manifest_path, guard_path = self.fixture(
            gh,
            extra_guard=extra,
            asserts={"core-2": True, "core-3": True},
        )
        gen.cleanup(write=True)
        guard_after = cg.GuardTest(guard_path)
        # Id-set не меняется: записи не удаляются (I6).
        self.assertEqual(
            guard_after.literal_ids(cg.ID_GUARD_TEST),
            {"core-1", "core-2", "core-3", "core-4"},
        )
        self.assertEqual(guard_after.literal_ids(cg.ENABLED_GUARD_TEST), {"core-1"})
        text = guard_path.read_text(encoding="utf-8")
        self.assertIn("len(POLICIES), 4)", text)
        self.assertIn("if policy.enabled),\n            1,", text)
        self.assertIn('self.assertFalse(POLICIES["core-2"].enabled)', text)
        self.assertIn('self.assertFalse(POLICIES["core-3"].enabled)', text)
        policies = mdm.load_policy(manifest_path)
        self.assertEqual(sum(1 for p in policies.values() if p.enabled), 1)

    def test_cleanup_is_idempotent(self) -> None:
        """Тест 16: I9; второй запуск — пустой diff и байт-идентичные файлы."""
        gh = FakeGH()
        gen, manifest_path, guard_path = self.fixture(gh)
        first = gen.cleanup(write=True)
        self.assertTrue(first.changed)
        snapshot = (manifest_path.read_bytes(), guard_path.read_bytes())
        second = gen.cleanup(write=True)
        self.assertFalse(second.changed)
        self.assertFalse(second.manifest_diff)
        self.assertFalse(second.guard_diff)
        self.assertNotIn(
            "disable", {action.action for action in second.actions}
        )
        self.assertEqual(
            (manifest_path.read_bytes(), guard_path.read_bytes()), snapshot
        )

    def test_cleanup_does_not_touch_disabled(self) -> None:
        """Тест 17: I6; disabled audit-запись не читается и не переписывается."""
        gh = FakeGH()
        gen, manifest_path, _ = self.fixture(gh)
        before = self.block_text(manifest_path, "core-4")
        outcome = gen.cleanup(all_records=True, write=True)
        self.assertIn(
            ("report", "core-4"),
            {(action.action, action.channel) for action in outcome.actions},
        )
        self.assertEqual(self.block_text(manifest_path, "core-4"), before)
        self.assertNotIn(
            f"/repos/{CORE}/pulls/4", [path for _, path in gh.calls]
        )

    def test_cleanup_reports_stale_repo_on_404(self) -> None:
        """Enabled-канал на переименованный репо: E-STALE-REPO, не тишина."""
        gh = FakeGH()
        manifest = manifest_text(
            channel_yaml(
                "core-9",
                pr=9,
                repo="free-autonomy-harness/harness-core",
                head_ref="feat/old",
            )
        )
        gen, manifest_path, _ = self.setup_gen(
            gh, manifest=manifest, guard=guard_text({"core-9"}, {"core-9"})
        )
        outcome = gen.cleanup(write=True)
        self.assertIn("E-STALE-REPO", [f.code for f in outcome.findings])
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                cg.report_cleanup(
                    outcome, json_output=False, write=True, strict=False
                ),
                1,
            )

    def test_cleanup_dry_run_writes_nothing(self) -> None:
        gh = FakeGH()
        gen, manifest_path, guard_path = self.fixture(gh)
        before = (manifest_path.read_bytes(), guard_path.read_bytes())
        outcome = gen.cleanup()  # dry-run по умолчанию
        self.assertTrue(outcome.changed)
        self.assertIn("-    enabled: true", outcome.manifest_diff)
        self.assertIn("+    enabled: false", outcome.manifest_diff)
        self.assertEqual(
            (manifest_path.read_bytes(), guard_path.read_bytes()), before
        )
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = cg.report_cleanup(
                outcome, json_output=True, write=False, strict=False
            )
        payload = json.loads(stdout.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(payload["command"], "cleanup")
        self.assertEqual(payload["exit_code"], 0)
        self.assertTrue(payload["actions"])

    def test_cleanup_refuses_state_drift_before_write(self) -> None:
        gh = FakeGH()
        gen, manifest_path, guard_path = self.fixture(gh)
        calls = {"n": 0}

        def drifting_pull(query, path):
            calls["n"] += 1
            if calls["n"] == 1:
                return pull(
                    2,
                    head_ref="feat/two",
                    state="closed",
                    merged_at=self.MERGED_AT,
                    closed_at=self.MERGED_AT,
                    merge_commit_sha=self.MERGE_SHA,
                    mergeable=None,
                    mergeable_state=None,
                )
            return pull(2, head_ref="feat/two")

        gh.route(f"/repos/{CORE}/pulls/2", drifting_pull)
        before = (manifest_path.read_bytes(), guard_path.read_bytes())
        with self.assertRaises(cg.ChannelGenError) as ctx:
            gen.cleanup(write=True)
        self.assertIn("TOCTOU", str(ctx.exception))
        self.assertEqual(
            (manifest_path.read_bytes(), guard_path.read_bytes()), before
        )

    def test_parse_backlog_marker_requires_reason_owner_date(self) -> None:
        self.assertEqual(
            cg.parse_backlog_marker(
                "dispatch pending; owner merge-queue; since 2026-12-17"
            ),
            ("dispatch pending", "merge-queue", "2026-12-17"),
        )
        for malformed in (
            None,
            "",
            "dispatch pending",
            "owner merge-queue; since 2026-12-17",  # нет причины
            "since 2026-12-17",  # нет owner
            "owner merge-queue",  # нет даты
        ):
            self.assertIsNone(cg.parse_backlog_marker(malformed), malformed)


class WriteSafetyTest(ChannelGenCase):
    """§7.2 тесты 31–32 + no-write/dirty/revert (I6, I11, I12)."""

    def test_comments_and_order_preserved(self) -> None:
        gh = FakeGH()
        old_blocks = (
            channel_yaml(
                "core-1",
                pr=1,
                enabled=False,
                comments=("audit record 1;",),
                paths=["src/a.py"],
            ),
            channel_yaml(
                "core-2",
                pr=2,
                head_ref="feat/pr-2",
                comments=("wave comment;", f"Verified head {'c' * 40};"),
                paths=["src/b.py", "src/a.py"],
            ),
            channel_yaml("fah-work-3", repo=WORK, pr=3, enabled=False, native="[test]"),
        )
        manifest = manifest_text(*old_blocks)
        guard = guard_text({"core-1", "core-2", "fah-work-3"}, {"core-2"})
        manifest_path = self.write("manual-dev-channels.yml", manifest)
        guard_path = self.write("test_guard.py", guard)
        gen = cg.ChannelGen(
            cg.ApiCache(gh),
            cg.PolicyManifest(manifest_path),
            cg.GuardTest(guard_path),
        )
        route_pr(gh, CORE, pull(309, head_ref="feat/pr-309"))
        gen.add(CORE, [309], write=True)
        new_text = manifest_path.read_text(encoding="utf-8")
        # Append-only: все прежние байты (комментарии, порядок) на месте.
        self.assertTrue(new_text.startswith(manifest.rstrip("\n")))
        before = cg.PolicyManifest(self.write("before.yml", manifest))
        self.assertEqual(before.raw_ids(), ["core-1", "core-2", "fah-work-3"])
        after = cg.PolicyManifest(manifest_path)
        self.assertEqual(
            after.raw_ids(),
            ["core-1", "core-2", "fah-work-3", "core-309"],
        )
        for block in before.blocks:
            old_lines = before.lines[block.start : min(block.end, len(before.lines))]
            new_lines = after.lines[block.start : block.start + len(old_lines)]
            self.assertEqual(old_lines, new_lines, block.channel_id)
        self.assertGreater(
            cg.comment_line_count(new_text), cg.comment_line_count(manifest)
        )

    def test_manifest_always_loads_after_write(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        guard = guard_text({"core-1"}, set())
        manifest_path = self.write("manual-dev-channels.yml", manifest)
        guard_path = self.write("test_guard.py", guard)
        gen = cg.ChannelGen(
            cg.ApiCache(gh),
            cg.PolicyManifest(manifest_path),
            cg.GuardTest(guard_path),
        )
        route_pr(gh, CORE, pull(309, head_ref="feat/pr-309"))
        gen.add(CORE, [309], write=True)
        # strict load_policy после записи.
        policies = mdm.load_policy(manifest_path)
        self.assertTrue(policies["core-309"].enabled)
        guard_after = cg.GuardTest(guard_path)
        self.assertIsNotNone(guard_after.literal_ids(cg.ID_GUARD_TEST))
        compile(guard_after.text, str(guard_path), "exec")

    def test_failed_validation_reverts_both_files(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        guard = guard_text({"core-1"}, set())
        manifest_path = self.write("manual-dev-channels.yml", manifest)
        guard_path = self.write("test_guard.py", guard)
        gen = cg.ChannelGen(
            cg.ApiCache(gh),
            cg.PolicyManifest(manifest_path),
            cg.GuardTest(guard_path),
        )
        route_pr(gh, CORE, pull(309, head_ref="feat/pr-309"))
        with mock.patch.object(
            cg,
            "load_policy",
            side_effect=mdm.ManualDevMergeError("boom"),
        ):
            with self.assertRaises(cg.ChannelGenError) as ctx:
                gen.add(CORE, [309], write=True)
        self.assertIn("reverted", str(ctx.exception))
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)
        self.assertEqual(guard_path.read_text(encoding="utf-8"), guard)
        leftovers = [
            path.name
            for path in self.dir.iterdir()
            if "channel-gen" in path.name
        ]
        self.assertEqual(leftovers, [])

    def test_failed_guard_compile_reverts(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        guard = guard_text({"core-1"}, set())
        manifest_path = self.write("manual-dev-channels.yml", manifest)
        guard_path = self.write("test_guard.py", guard)
        gen = cg.ChannelGen(
            cg.ApiCache(gh),
            cg.PolicyManifest(manifest_path),
            cg.GuardTest(guard_path),
        )
        route_pr(gh, CORE, pull(309, head_ref="feat/pr-309"))
        with mock.patch.object(
            cg, "compile", create=True, side_effect=SyntaxError("bad guard")
        ):
            with self.assertRaises(cg.ChannelGenError) as ctx:
                gen.add(CORE, [309], write=True)
        self.assertIn("reverted", str(ctx.exception))
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)
        self.assertEqual(guard_path.read_text(encoding="utf-8"), guard)

    def test_post_write_validation_catches_implicit_concat(self) -> None:
        # Мутация guard_add_id: убрать запятую у предыдущего элемента.
        # Literal-скан видит оба id, compile проходит, но AST-элемент один.
        gh = FakeGH()
        manifest = manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        guard = guard_text({"core-1"}, set())
        manifest_path = self.write("manual-dev-channels.yml", manifest)
        guard_path = self.write("test_guard.py", guard)
        gen = cg.ChannelGen(
            cg.ApiCache(gh),
            cg.PolicyManifest(manifest_path),
            cg.GuardTest(guard_path),
        )
        route_pr(gh, CORE, pull(309, head_ref="feat/pr-309"))
        real = cg.guard_add_id

        def concatenating(text: str, test_name: str, new_id: str) -> str:
            edited = real(text, test_name, new_id)
            return edited.replace('"core-1",', '"core-1"', 1)

        with mock.patch.object(cg, "guard_add_id", side_effect=concatenating):
            with self.assertRaises(cg.ChannelGenError) as ctx:
                gen.add(CORE, [309], write=True)
        self.assertIn("reverted", str(ctx.exception))
        self.assertIn("separate element", str(ctx.exception))
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)
        self.assertEqual(guard_path.read_text(encoding="utf-8"), guard)

    def test_write_failure_on_second_target_reverts_both_files(self) -> None:
        """Частичная запись (манифест записан, guard упал) откатывается."""
        gh = FakeGH()
        manifest = manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        guard = guard_text({"core-1"}, set())
        manifest_path = self.write("manual-dev-channels.yml", manifest)
        guard_path = self.write("test_guard.py", guard)
        gen = cg.ChannelGen(
            cg.ApiCache(gh),
            cg.PolicyManifest(manifest_path),
            cg.GuardTest(guard_path),
        )
        route_pr(gh, CORE, pull(309, head_ref="feat/pr-309"))
        before_manifest = manifest_path.read_bytes()
        before_guard = guard_path.read_bytes()
        real_replace = os.replace

        def failing_replace(src, dst):
            # Падает только штатная запись второго target (guard); revert
            # (.revert) и запись манифеста проходят.
            if str(src).endswith(".channel-gen.tmp") and Path(dst) == guard_path:
                raise OSError("simulated disk failure on second target")
            return real_replace(src, dst)

        with mock.patch.object(cg.os, "replace", side_effect=failing_replace):
            with self.assertRaises(cg.ChannelGenError) as ctx:
                gen.add(CORE, [309], write=True)
        self.assertIn("reverted", str(ctx.exception))
        self.assertEqual(manifest_path.read_bytes(), before_manifest)
        self.assertEqual(guard_path.read_bytes(), before_guard)

    def test_write_refuses_dirty_worktree(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        guard = guard_text({"core-1"}, set())
        manifest_path = self.write("manual-dev-channels.yml", manifest)
        guard_path = self.write("test_guard.py", guard)
        gen = cg.ChannelGen(
            cg.ApiCache(gh),
            cg.PolicyManifest(manifest_path),
            cg.GuardTest(guard_path),
        )
        route_pr(gh, CORE, pull(309, head_ref="feat/pr-309"))
        with mock.patch.object(
            cg, "git_dirty_lines", return_value=["M manual-dev-channels.yml"]
        ):
            with self.assertRaises(cg.ChannelGenError) as ctx:
                gen.add(CORE, [309], write=True)
        self.assertIn("чужие правки", str(ctx.exception))
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)

    def test_self_dry_run_writes_nothing(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        guard = guard_text({"core-1"}, set())
        manifest_path = self.write("manual-dev-channels.yml", manifest)
        guard_path = self.write("test_guard.py", guard)
        gen = cg.ChannelGen(
            cg.ApiCache(gh),
            cg.PolicyManifest(manifest_path),
            cg.GuardTest(guard_path),
        )
        route_pr(
            gh,
            SELF,
            pull(74, head_ref="feat/channel-gen-pr2"),
            files=POLICY_FILES,
        )
        outcome = gen.self_channel(74, write=False)
        self.assertTrue(outcome.changed)
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)
        self.assertEqual(guard_path.read_text(encoding="utf-8"), guard)

    def test_add_bumps_count_asserts(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        guard = (
            guard_text({"core-1"}, set()).rstrip("\n")
            + "\n        self.assertEqual(len(POLICIES), 1)\n"
            + "        self.assertEqual(\n"
            + "            sum(1 for policy in POLICIES.values() if policy.enabled),\n"
            + "            0,\n"
            + "        )\n"
        )
        manifest_path = self.write("manual-dev-channels.yml", manifest)
        guard_path = self.write("test_guard.py", guard)
        gen = cg.ChannelGen(
            cg.ApiCache(gh),
            cg.PolicyManifest(manifest_path),
            cg.GuardTest(guard_path),
        )
        route_pr(gh, CORE, pull(309, head_ref="feat/pr-309"))
        gen.add(CORE, [309], write=True)
        text = guard_path.read_text(encoding="utf-8")
        self.assertIn("len(POLICIES), 2)", text)
        self.assertIn("if policy.enabled),\n            1,", text)
        # strict-манифест и guard-счётчики согласованы.
        policies = mdm.load_policy(manifest_path)
        self.assertEqual(len(policies), 2)

    def test_stale_count_assert_fails_validation_and_reverts(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        guard = (
            guard_text({"core-1"}, set()).rstrip("\n")
            + "\n        self.assertEqual(len(POLICIES), 999)\n"
        )
        manifest_path = self.write("manual-dev-channels.yml", manifest)
        guard_path = self.write("test_guard.py", guard)
        gen = cg.ChannelGen(
            cg.ApiCache(gh),
            cg.PolicyManifest(manifest_path),
            cg.GuardTest(guard_path),
        )
        route_pr(gh, CORE, pull(309, head_ref="feat/pr-309"))
        with self.assertRaises(cg.ChannelGenError) as ctx:
            gen.add(CORE, [309], write=True)
        self.assertIn("reverted", str(ctx.exception))
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)
        self.assertEqual(guard_path.read_text(encoding="utf-8"), guard)

    def test_no_github_write_calls_full_flow(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        manifest_path = self.write("manual-dev-channels.yml", manifest)
        guard_path = self.write("test_guard.py", guard_text({"core-1"}, set()))
        gen = cg.ChannelGen(
            cg.ApiCache(gh),
            cg.PolicyManifest(manifest_path),
            cg.GuardTest(guard_path),
        )
        gh.route(f"/repos/{CORE}/pulls", Paginated([{"number": 309}]))
        route_pr(gh, CORE, pull(309, head_ref="feat/pr-309"))
        route_pr(
            gh,
            SELF,
            pull(74, head_ref="feat/channel-gen-pr2"),
            files=POLICY_FILES,
        )
        gen.scan([CORE], [309])
        gen.check()
        gen.add(CORE, [309], write=True)
        # add записал файлы: чтобы следующая мутация не упёрлась в dirty-guard,
        # фиксируем их как точку отсчёта.
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "after add")
        gen.self_channel(74, write=True)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "after self")
        # cleanup: все живые PR открыты → только GET, ни одной записи.
        gen.cleanup(write=True)
        self.assertTrue(gh.calls)
        self.assertEqual({method for method, _ in gh.calls}, {"get"})

    def test_git_dirty_lines_fail_closed_outside_git(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "file.yml"
            path.write_text("x\n", encoding="utf-8")
            with self.assertRaises(cg.ChannelGenError) as ctx:
                cg.git_dirty_lines([path])
        self.assertIn("worktree", str(ctx.exception))

    def test_git_dirty_lines_detects_modified_tracked_file(self) -> None:
        path = self.write("tracked.yml", "one\n")
        self.assertEqual(cg.git_dirty_lines([path]), [])
        path.write_text("two\n", encoding="utf-8")
        self.assertTrue(cg.git_dirty_lines([path]))

    def test_verified_comment_update_preserves_foreign_comments(self) -> None:
        manifest = manifest_text(
            channel_yaml(
                "core-1",
                pr=1,
                comments=(
                    "wave note: keep;",
                    f"Verified head {'a' * 40}; native test=success;",
                    "owner reminder: keep me too",
                ),
            )
        )
        path = self.write("manual-dev-channels.yml", manifest)
        before = cg.PolicyManifest(path)
        new_comment = cg.wrap_comment_segments([f"Verified head {'b' * 40}"])
        after_text = before.with_verified_comment("core-1", new_comment)
        self.assertIn("wave note: keep;", after_text)
        self.assertIn("owner reminder: keep me too", after_text)
        self.assertIn(f"Verified head {'b' * 40}", after_text)
        self.assertNotIn(f"Verified head {'a' * 40}", after_text)

    def test_verified_comment_update_removes_wrapped_audit_lines(self) -> None:
        audit = cg.wrap_comment_segments(
            [f"Verified head {'a' * 60}", "native test=success", "x" * 200]
        )
        self.assertGreater(len(audit), 2)
        comments = tuple(line[len("    # ") :] for line in audit)
        manifest = manifest_text(channel_yaml("core-1", pr=1, comments=comments))
        path = self.write("manual-dev-channels.yml", manifest)
        before = cg.PolicyManifest(path)
        new_comment = cg.wrap_comment_segments([f"Verified head {'b' * 40}"])
        after_text = before.with_verified_comment("core-1", new_comment)
        self.assertNotIn("x" * 50, after_text)
        self.assertNotIn(f"Verified head {'a' * 60}", after_text)
        self.assertIn(f"Verified head {'b' * 40}", after_text)
        self.assertIn("    enabled: true", after_text)

    def test_render_empty_allowed_paths_refuses(self) -> None:
        common = dict(
            channel_id="core-1",
            enabled=True,
            repository=CORE,
            base_ref="main",
            head_ref="feat/pr-1",
            pr=1,
            native_checks=("test",),
            comment_lines=["    # Verified head abc"],
        )
        with self.assertRaises(cg.ChannelGenError):
            cg.render_channel_block(**common, allowed_paths=[])
        rendered = cg.render_channel_block(**common, allowed_paths=None)
        self.assertIn("    allowed_paths: null", rendered)


class BoundedReadsTest(ChannelGenCase):
    """Bounded no-follow чтение файлов канала (манифест/guard) и gh JSON."""

    def test_manifest_at_limit_parses_identically(self) -> None:
        base = manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        pad_len = cg.MAX_CHANNEL_FILE_BYTES - len(base.encode("utf-8"))
        self.assertGreater(pad_len, 0)
        # Ровно на лимите: хвостовой YAML-комментарий, байты канала не меняются.
        filler = "#" * (pad_len - len("# bounded-at-limit\n")) + "# bounded-at-limit\n"
        text = base + filler
        self.assertEqual(len(text.encode("utf-8")), cg.MAX_CHANNEL_FILE_BYTES)
        path = self.dir / "manual-dev-channels.yml"
        path.write_text(text, encoding="utf-8")
        manifest = cg.PolicyManifest(path)
        self.assertEqual(manifest.text, text)
        self.assertEqual(manifest.raw_ids(), ["core-1"])
        policies = manifest.policies()
        self.assertEqual(list(policies), ["core-1"])
        self.assertFalse(policies["core-1"].enabled)

    def test_oversized_manifest_uses_existing_error_path(self) -> None:
        base = manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        path = self.dir / "manual-dev-channels.yml"
        path.write_text(
            base + "#" * (cg.MAX_CHANNEL_FILE_BYTES + 1), encoding="utf-8"
        )
        with self.assertRaises(cg.ChannelGenError) as ctx:
            cg.PolicyManifest(path)
        self.assertIn("cannot read manifest", str(ctx.exception))
        self.assertIn("too large", str(ctx.exception))

    def test_symlink_manifest_rejected_without_following(self) -> None:
        target = self.write(
            "real.yml", manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        )
        link = self.dir / "link.yml"
        link.symlink_to(target)
        with self.assertRaises(cg.ChannelGenError) as ctx:
            cg.PolicyManifest(link)
        self.assertIn("cannot read manifest", str(ctx.exception))
        self.assertIn("symlink", str(ctx.exception))

    def test_non_regular_manifest_rejected(self) -> None:
        path = self.dir / "dir.yml"
        path.mkdir()
        with self.assertRaises(cg.ChannelGenError) as ctx:
            cg.PolicyManifest(path)
        self.assertIn("cannot read manifest", str(ctx.exception))

    def test_oversized_policy_load_fails_closed(self) -> None:
        path = self.dir / "policy.yml"
        path.write_text("#" * (mdm.MAX_POLICY_FILE_BYTES + 1), encoding="utf-8")
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            mdm.load_policy(path)
        self.assertIn("cannot read channel policy", str(ctx.exception))
        self.assertIn("too large", str(ctx.exception))

    def test_symlink_policy_load_rejected(self) -> None:
        target = self.write(
            "real.yml", manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        )
        link = self.dir / "policy-link.yml"
        link.symlink_to(target)
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            mdm.load_policy(link)
        self.assertIn("cannot read channel policy", str(ctx.exception))
        self.assertIn("symlink", str(ctx.exception))

    def test_guard_at_limit_parses_identically(self) -> None:
        base = guard_text({"core-1"}, set())
        pad_len = cg.MAX_CHANNEL_FILE_BYTES - len(base.encode("utf-8"))
        filler = "#" * (pad_len - len("# end\n")) + "# end\n"
        text = base + filler
        self.assertEqual(len(text.encode("utf-8")), cg.MAX_CHANNEL_FILE_BYTES)
        path = self.dir / "test_guard.py"
        path.write_text(text, encoding="utf-8")
        guard = cg.GuardTest(path)
        self.assertEqual(guard.text, text)
        self.assertEqual(guard.literal_ids(cg.ID_GUARD_TEST), {"core-1"})

    def test_oversized_and_symlink_guard_fail_closed(self) -> None:
        over = self.dir / "over_guard.py"
        over.write_text("#" * (cg.MAX_CHANNEL_FILE_BYTES + 1), encoding="utf-8")
        with self.assertRaises(cg.ChannelGenError) as ctx:
            cg.GuardTest(over)
        self.assertIn("cannot read guard", str(ctx.exception))
        self.assertIn("too large", str(ctx.exception))
        real = self.write("real_guard.py", guard_text({"core-1"}, set()))
        link = self.dir / "link_guard.py"
        link.symlink_to(real)
        with self.assertRaises(cg.ChannelGenError) as ctx:
            cg.GuardTest(link)
        self.assertIn("cannot read guard", str(ctx.exception))
        self.assertIn("symlink", str(ctx.exception))

    def test_missing_guard_still_means_not_exists(self) -> None:
        guard = cg.GuardTest(self.dir / "missing-guard.py")
        self.assertFalse(guard.exists)
        self.assertIsNone(guard.text)

    def test_write_reload_reads_bounded_no_follow(self) -> None:
        gh = FakeGH()
        manifest = manifest_text(channel_yaml("core-1", pr=1, enabled=False))
        guard = guard_text({"core-1"}, set())
        manifest_path = self.write("manual-dev-channels.yml", manifest)
        guard_path = self.write("test_guard.py", guard)
        gen = cg.ChannelGen(
            cg.ApiCache(gh),
            cg.PolicyManifest(manifest_path),
            cg.GuardTest(guard_path),
        )
        route_pr(gh, CORE, pull(309, head_ref="feat/pr-309"))
        # Подмена guard на симлинк после конструирования: add обязан
        # отвергнуть её bounded/no-follow чтением (fail-closed, без записи).
        outside = self.dir.parent / f"outside-{os.getpid()}.txt"
        outside.write_text(guard, encoding="utf-8")
        self.addCleanup(lambda: outside.unlink(missing_ok=True))
        guard_path.unlink()
        guard_path.symlink_to(outside)
        with self.assertRaises(cg.ChannelGenError) as ctx:
            gen.add(CORE, [309], write=True)
        self.assertIn("guard", str(ctx.exception))
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest)


class RealManifestSmokeTest(unittest.TestCase):
    def test_check_offline_on_repository_manifest(self) -> None:
        before = cg.DEFAULT_MANIFEST.read_text(encoding="utf-8")
        gen = cg.ChannelGen(
            None,
            cg.PolicyManifest(cg.DEFAULT_MANIFEST),
            cg.GuardTest(cg.DEFAULT_GUARD_TEST),
        )
        result = gen.check(offline=True)
        codes = {finding.code for finding in result.findings}
        self.assertNotIn("E-SCHEMA", codes)
        self.assertNotIn("E-DUP-ID", codes)
        self.assertNotIn("E-GUARD-ID", codes)
        self.assertNotIn("E-GUARD-ENABLED", codes)
        self.assertEqual(result.exit_code(), 0)
        # W-PATHS-UNSORTED допустим только для enabled-каналов: disabled
        # audit-записи не должны красить --strict CI.
        policies = gen.manifest.policies()
        for finding in result.findings:
            if finding.code == "W-PATHS-UNSORTED":
                self.assertTrue(policies[finding.channel].enabled, finding.channel)
        self.assertEqual(cg.DEFAULT_MANIFEST.read_text(encoding="utf-8"), before)


if __name__ == "__main__":
    unittest.main()


class GhClientBoundTest(unittest.TestCase):
    """gh.GitHub: ограниченное чтение HTTP-ответа (fail-closed)."""

    def test_oversized_response_fails_closed(self) -> None:
        import gh as gh_mod

        class Resp:
            def __init__(self, data: bytes) -> None:
                self._data = data

            def read(self, n: int = -1) -> bytes:
                return self._data if n < 0 else self._data[:n]

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        padded = b"[" + b" " * gh_mod.MAX_RESPONSE_BYTES + b"]"
        with mock.patch.object(
            gh_mod.urllib.request, "urlopen", return_value=Resp(padded)
        ):
            with self.assertRaises(RuntimeError) as ctx:
                gh_mod.GitHub(token="x").get("/repos/o/r")
        self.assertIn("too large", str(ctx.exception))

    def test_at_limit_response_parses(self) -> None:
        import gh as gh_mod

        class Resp:
            def __init__(self, data: bytes) -> None:
                self._data = data

            def read(self, n: int = -1) -> bytes:
                return self._data if n < 0 else self._data[:n]

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        payload = b"[]"
        padded = payload + b" " * (gh_mod.MAX_RESPONSE_BYTES - len(payload))
        with mock.patch.object(
            gh_mod.urllib.request, "urlopen", return_value=Resp(padded)
        ):
            self.assertEqual(gh_mod.GitHub(token="x").get("/repos/o/r"), [])
