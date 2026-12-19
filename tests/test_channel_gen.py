"""Тесты read-only ``channel_gen`` (PR1: scan/check).

Контракт: только GET (мутирующих методов нет by design), никаких записей в
файлы, детерминированные вердикты scan и коды находок check (схема, дубли,
guard-множества, enabled-on-merged, drift, strict exit code, offline).
"""
from __future__ import annotations

import contextlib
import copy
import io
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
from gh import GitHubError  # noqa: E402

CORE = "free-autonomy-harness/fah-core"
WORK = "free-autonomy-harness/fah-work"
OAUTH = "free-autonomy-harness/dev-oauth"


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


class ChannelGenCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def write(self, name: str, text: str) -> Path:
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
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
            channel_yaml(
                "core-1", pr=7, head_ref="feat/one", paths=["a.py"]
            ),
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
                comments=("enabled-on-merged: dispatch pending",),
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


class Pr1ScopeTest(ChannelGenCase):
    def test_mutating_commands_are_explicit_not_in_pr1(self) -> None:
        for command in ("add", "cleanup", "self"):
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = cg.main([command])
            self.assertEqual(code, 2)
            self.assertIn("not in PR1", stderr.getvalue())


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
