"""Тесты ``channel_cleanup``: автоматическая чистка мёртвых каналов.

Контракт (владелец 2026-12-23: «дай возможность харнесу самому их отключать и
чистить»): контур сам делает dry-run, при наличии целей -- ``cleanup --write``,
пересчитывает exact-set guard, открывает/обновляет policy-PR с self-каналом и
audit-таблицей.  Каналы живых open PR не выключаются, disabled audit-записи не
удаляются, backlog-маркер уважается, ошибка API -- отказ, а не «мёртвый»
канал.  Ничего не мержится и не диспатчится: PR идёт обычным гейтом.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import auto_channel as ac  # noqa: E402
import channel_cleanup as cc  # noqa: E402
import channel_gen as cg  # noqa: E402
from gh import GitHubError  # noqa: E402

CORE = "free-autonomy-harness/fah-core"
SELF = "free-autonomy-harness/fah-manage-settings"
SELF_PR = 42
SELF_SHA = f"{SELF_PR:040x}"
POLICY_FILES = ["manual-dev-channels.yml", "tests/test_manual_dev_merge.py"]
MERGED_AT = "2026-12-20T10:00:00Z"
CLOSED_AT = "2026-12-21T10:00:00Z"
MERGE_SHA = "d" * 40
BACKLOG = "enabled-on-merged: dispatch pending; owner merge-queue; since 2026-12-17"


# --------------------------------------------------------------------- fakes
class FakeReadGH:
    """GET-only двойник ``gh.GitHub``: prefix-маршруты с границей пути.

    Граница важна: ``/pulls/4`` не должен перехватывать ``/pulls/42``.
    """

    def __init__(self) -> None:
        self._routes: list[tuple[str, object]] = []
        self.calls: list[str] = []

    def route(self, prefix: str, payload: object) -> "FakeReadGH":
        self._routes = [(p, v) for p, v in self._routes if p != prefix]
        self._routes.append((prefix, payload))
        return self

    def get(self, path: str):
        self.calls.append(path)
        # Самый длинный подходящий prefix: /pulls/42/files не должен
        # перехватываться маршрутом /pulls/42.
        for prefix, payload in sorted(
            self._routes, key=lambda route: len(route[0]), reverse=True
        ):
            if (
                path == prefix
                or path.startswith(prefix + "/")
                or path.startswith(prefix + "?")
            ):
                if isinstance(payload, Exception):
                    raise payload
                return payload(path) if callable(payload) else payload
        raise GitHubError(404, f"no fake route for {path}", path)


class CleanupRunner:
    """``git`` -- реальный subprocess в тестовом репо, ``gh`` -- in-memory PR.

    Повторяет контракт ``ac.Runner`` (run(argv, cwd, check)): приложение
    работает с ним как с настоящим, но PR-состояние GitHub живёт в памяти
    теста (создание, редактирование, список).
    """

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.prs: list[dict] = []
        self.next_number = SELF_PR

    def run(self, argv, *, cwd=None, check=False):
        argv = [str(arg) for arg in argv]
        self.calls.append(argv)
        if argv[0] == "gh":
            result = self._gh(argv)
        else:
            proc = subprocess.run(
                argv,
                cwd=str(cwd) if cwd is not None else None,
                capture_output=True,
                text=True,
            )
            result = ac.CommandResult(proc.returncode, proc.stdout, proc.stderr)
        if check and result.returncode != 0:
            raise cc.ChannelCleanupError(
                f"command failed ({result.returncode}): "
                f"{(result.stderr or result.stdout).strip()[:200]}"
            )
        return result

    @staticmethod
    def _opts(argv: list[str], start: int = 3) -> dict[str, str]:
        rest = argv[start:]
        return dict(zip(rest[0::2], rest[1::2]))

    def _gh(self, argv: list[str]) -> ac.CommandResult:
        if argv[1:3] == ["pr", "list"]:
            return ac.CommandResult(0, json.dumps(self.prs))
        if argv[1:3] == ["pr", "create"]:
            opts = self._opts(argv)
            number = self.next_number
            self.next_number += 1
            self.prs.append(
                {
                    "number": number,
                    "title": opts["--title"],
                    "headRefName": opts["--head"],
                    "headRepositoryOwner": {"login": "free-autonomy-harness"},
                    "isCrossRepository": False,
                    "body": opts["--body"],
                }
            )
            return ac.CommandResult(0, f"https://example.test/pull/{number}\n")
        if argv[1:3] == ["pr", "view"]:
            branch = argv[3]
            # Как gh в нашем репо: fork-PR с тем же именем ветки не находится.
            pr = next(
                p
                for p in self.prs
                if p["headRefName"] == branch and not p.get("isCrossRepository")
            )
            return ac.CommandResult(
                0,
                json.dumps(
                    {"number": pr["number"], "url": f"https://example.test/pull/{pr['number']}"}
                ),
            )
        if argv[1:3] == ["pr", "edit"]:
            number = int(argv[3])
            opts = self._opts(argv, start=4)
            pr = next(p for p in self.prs if p["number"] == number)
            for flag, value in opts.items():
                if flag == "--title":
                    pr["title"] = value
                elif flag == "--body":
                    pr["body"] = value
            return ac.CommandResult(0, "https://example.test/pull/\n")
        raise AssertionError(f"unexpected gh call: {argv}")


# ----------------------------------------------------------------- fixtures
def pull(
    number: int,
    *,
    head_ref: str | None = None,
    state: str = "open",
    merged_at: str | None = None,
    closed_at: str | None = None,
    merge_commit_sha: str | None = None,
) -> dict:
    return {
        "number": number,
        "state": state,
        "merged_at": merged_at,
        "closed_at": closed_at,
        "merge_commit_sha": merge_commit_sha,
        "updated_at": merged_at or closed_at or "2026-12-22T00:00:00Z",
        "head": {"ref": head_ref or f"feat/pr-{number}", "sha": f"{number:040x}"},
        "base": {"ref": "main"},
    }


def channel_yaml(
    channel_id: str,
    *,
    enabled: bool = True,
    repo: str = CORE,
    pr: int = 1,
    head_ref: str | None = None,
    comments: tuple[str, ...] = (),
) -> str:
    lines = [f"  {channel_id}:"]
    lines.extend(f"    # {comment}" for comment in comments)
    lines.append(f"    enabled: {'true' if enabled else 'false'}")
    lines.append(f"    repository: {repo}")
    lines.append("    base_ref: main")
    lines.append(f"    head_ref: {head_ref or f'feat/pr-{pr}'}")
    lines.append(f"    pr: {pr}")
    lines.append("    native_checks: [test]")
    lines.append("    issue: null")
    lines.append("    issue_repo: null")
    lines.append("    allowed_paths: null")
    return "\n".join(lines)


def manifest_text(*blocks: str) -> str:
    return (
        "version: 1\nowner: free-autonomy-harness\nchannels:\n"
        + "\n\n".join(blocks)
        + "\n"
    )


def guard_text(
    ids: set[str],
    enabled: set[str],
    *,
    asserts: dict[str, bool] | None = None,
    alias_asserts: dict[str, bool] | None = None,
    total: int | None = None,
    enabled_sum: int | None = None,
) -> str:
    id_lines = "\n".join(f'                "{item}",' for item in sorted(ids))
    enabled_lines = "\n".join(f'                "{item}",' for item in sorted(enabled))
    assert_lines = "\n".join(
        f'        self.{"assertTrue" if value else "assertFalse"}('
        f'POLICIES["{cid}"].enabled)'
        for cid, value in sorted((asserts or {}).items())
    )
    alias_lines = "\n".join(
        f'        alias_{cid.replace("-", "_")} = POLICIES["{cid}"]\n'
        f'        self.{"assertTrue" if value else "assertFalse"}('
        f'alias_{cid.replace("-", "_")}.enabled)'
        for cid, value in sorted((alias_asserts or {}).items())
    )
    if alias_lines:
        alias_lines = "\n" + alias_lines
    counters = ""
    if total is not None:
        counters += f"\n        self.assertEqual(len(POLICIES), {total})"
    if enabled_sum is not None:
        counters += (
            "\n        self.assertEqual(\n"
            "            sum(1 for policy in POLICIES.values() if policy.enabled),\n"
            f"            {enabled_sum},\n"
            "        )"
        )
    return f'''"""Guard fixture."""
import unittest

POLICIES = {{}}


class GuardTest(unittest.TestCase):
    def test_enabled_channels_are_exactly_the_current_open_wave(self) -> None:
        self.assertEqual(
            {{cid for cid, p in POLICIES.items() if p.enabled}},
            {{
{enabled_lines}
            }},
        )

    def test_required_channels_and_frozen_policy_are_exact(self) -> None:
{assert_lines}{alias_lines}{counters}
        self.assertEqual(
            set(POLICIES),
            {{
{id_lines}
            }},
        )
'''


def wrapped_guard(body: str) -> str:
    """Тело метода -> минимальный валидный guard-файл для AST-правок."""
    return "class GuardTest(unittest.TestCase):\n    def test(self) -> None:\n" + body


class GuardAssertRewriteTest(unittest.TestCase):
    """AST-правка точечных assert'ов канала: exact channel, alias, идемпотентно.

    Только top-level ``assertTrue/assertFalse(<chan>.enabled)`` (в т.ч.
    ``self.`` и многострочные), где ``<chan>`` -- ``POLICIES["id"]`` или
    однозначный alias этой же области.  Чужие каналы, неоднозначные alias'ы
    и прочие атрибуты не трогаются; повторный прогон -- no-op.
    """

    def test_alias_assert_true_flips_to_false_and_back(self) -> None:
        text = wrapped_guard(
            '        core1 = POLICIES["core-1"]\n'
            "        self.assertTrue(core1.enabled)\n"
        )
        disabled = cg.guard_set_assert(text, "core-1", False)
        self.assertEqual(
            disabled,
            wrapped_guard(
                '        core1 = POLICIES["core-1"]\n'
                "        self.assertFalse(core1.enabled)\n"
            ),
        )
        # Идемпотентность: уже выключенный не меняется.
        self.assertEqual(cg.guard_set_assert(disabled, "core-1", False), disabled)
        # Обратный флип возвращает исходный текст.
        self.assertEqual(cg.guard_set_assert(disabled, "core-1", True), text)

    def test_direct_literal_and_bare_forms(self) -> None:
        direct = wrapped_guard(
            '        self.assertTrue(POLICIES["core-2"].enabled)\n'
        )
        self.assertEqual(
            cg.guard_set_assert(direct, "core-2", False),
            wrapped_guard('        self.assertFalse(POLICIES["core-2"].enabled)\n'),
        )
        bare = wrapped_guard(
            '        assertFalse(POLICIES["core-2"].enabled)\n'
        )
        self.assertEqual(
            cg.guard_set_assert(bare, "core-2", True),
            wrapped_guard('        assertTrue(POLICIES["core-2"].enabled)\n'),
        )

    def test_multiline_assert_is_flipped(self) -> None:
        text = wrapped_guard(
            '        core3 = POLICIES["core-3"]\n'
            "        self.assertTrue(\n"
            "            core3.enabled,\n"
            '            "message",\n'
            "        )\n"
        )
        result = cg.guard_set_assert(text, "core-3", False)
        self.assertIn("self.assertFalse(\n            core3.enabled,", result)
        self.assertEqual(cg.guard_set_assert(result, "core-3", False), result)

    def test_other_channels_and_attributes_are_not_touched(self) -> None:
        text = wrapped_guard(
            '        a = POLICIES["core-1"]\n'
            '        b = POLICIES["core-2"]\n'
            "        self.assertTrue(a.enabled)\n"
            "        self.assertTrue(b.enabled)\n"
            "        self.assertTrue(a.repository)\n"
            "        self.assertEqual(a.enabled, True)\n"
            "        self.assertTrue(not a.enabled)\n"
        )
        result = cg.guard_set_assert(text, "core-1", False)
        self.assertIn("self.assertFalse(a.enabled)", result)
        # Чужой канал и не-enabled атрибуты -- без изменений.
        self.assertIn("self.assertTrue(b.enabled)", result)
        self.assertIn("self.assertTrue(a.repository)", result)
        self.assertIn("self.assertEqual(a.enabled, True)", result)
        self.assertIn("self.assertTrue(not a.enabled)", result)

    def test_alias_is_scoped_to_its_method(self) -> None:
        text = (
            "class T(unittest.TestCase):\n"
            "    def a(self):\n"
            '        chan = POLICIES["core-1"]\n'
            "        self.assertTrue(chan.enabled)\n"
            "    def b(self):\n"
            '        chan = POLICIES["core-2"]\n'
            "        self.assertTrue(chan.enabled)\n"
        )
        result = cg.guard_set_assert(text, "core-1", False)
        self.assertEqual(result.count("self.assertFalse(chan.enabled)"), 1)
        self.assertEqual(result.count("self.assertTrue(chan.enabled)"), 1)
        # Второй метод (другой канал) не тронут.
        self.assertIn(
            '        chan = POLICIES["core-2"]\n'
            "        self.assertTrue(chan.enabled)",
            result,
        )

    def test_reassigned_alias_is_ambiguous_and_untouched(self) -> None:
        text = wrapped_guard(
            '        chan = POLICIES["core-1"]\n'
            '        chan = POLICIES["core-2"]\n'
            "        self.assertTrue(chan.enabled)\n"
        )
        self.assertEqual(cg.guard_set_assert(text, "core-1", False), text)
        self.assertEqual(cg.guard_set_assert(text, "core-2", False), text)

    def test_no_match_leaves_text_unchanged(self) -> None:
        text = wrapped_guard(
            '        self.assertTrue(POLICIES["core-1"].enabled)\n'
        )
        self.assertEqual(cg.guard_set_assert(text, "core-404", False), text)
        self.assertEqual(cg.guard_set_assert("x = 1\n", "core-1", False), "x = 1\n")
        self.assertEqual(cg.guard_set_assert("", "core-1", False), "")

    def test_result_keeps_valid_syntax_and_formatting(self) -> None:
        text = guard_text(
            {"core-1", "core-2"},
            {"core-1", "core-2"},
            asserts={"core-1": True, "core-2": True},
            alias_asserts={"core-2": True},
            total=2,
            enabled_sum=2,
        )
        result = cg.guard_set_assert(text, "core-2", False)
        compile(result, "<guard>", "exec")
        self.assertIn("self.assertFalse(alias_core_2.enabled)", result)
        # Форматирование остального файла сохранено: меняются только имена.
        self.assertEqual(result.count("assertFalse"), 2)
        self.assertEqual(result.replace("assertFalse", "assertTrue"), text)

    def test_unparsable_text_fails_closed(self) -> None:
        with self.assertRaises(cg.ChannelGenError):
            cg.guard_set_assert("def broken(:\n", "core-1", False)

    def test_states_report_exact_channels(self) -> None:
        text = wrapped_guard(
            '        a = POLICIES["core-1"]\n'
            "        self.assertFalse(a.enabled)\n"
            '        self.assertTrue(POLICIES["core-2"].enabled)\n'
            "        self.assertTrue(a.repository)\n"
        )
        self.assertEqual(
            cg.guard_assert_states(text),
            {"core-1": {False}, "core-2": {True}},
        )


class ChannelCleanupCase(unittest.TestCase):
    """Git-репо с реальным bare-origin + GET-only double GitHub API."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.origin = self.tmp / "origin.git"
        subprocess.run(
            ["git", "init", "-q", "--bare", str(self.origin)], check=True
        )
        self.root = self.tmp / "repo"
        self.root.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.reader = FakeReadGH()
        self.runner = CleanupRunner()
        self.out: list[str] = []

    # ------------------------------------------------------------------ git
    def git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", *args],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
        )

    def write(self, name: str, text: str) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def manifest_path(self) -> Path:
        return self.root / POLICY_FILES[0]

    def guard_path(self) -> Path:
        return self.root / POLICY_FILES[1]

    def block_text(self, channel_id: str) -> str:
        manifest = cg.PolicyManifest(self.manifest_path())
        block = manifest.block(channel_id)
        return "\n".join(manifest.lines[block.start : block.end])

    # -------------------------------------------------------------- fixture
    def route_pr(self, number: int, pr: dict) -> None:
        self.reader.route(f"/repos/{CORE}/pulls/{number}", pr)

    def route_self_pr(self) -> None:
        self.reader.route(
            f"/repos/{SELF}/pulls/{SELF_PR}",
            pull(SELF_PR, head_ref=cc.CLEANUP_BRANCH),
        )
        self.reader.route(
            f"/repos/{SELF}/pulls/{SELF_PR}/files",
            [{"filename": name, "status": "modified"} for name in POLICY_FILES],
        )
        self.reader.route(
            f"/repos/{SELF}/commits/{SELF_SHA}/check-runs",
            {
                "check_runs": [
                    {
                        "id": 1,
                        "name": "test",
                        "status": "completed",
                        "conclusion": "success",
                    }
                ]
            },
        )

    def fixture(self, *, alias_asserts: dict[str, bool] | None = None) -> None:
        """5 каналов: open, merged, closed, disabled, merged+backlog."""
        blocks = [
            channel_yaml("core-1", pr=1, head_ref="feat/one"),
            channel_yaml("core-2", pr=2, head_ref="feat/two"),
            channel_yaml("core-3", pr=3, head_ref="feat/three"),
            channel_yaml("core-4", enabled=False, pr=4, head_ref="feat/four"),
            channel_yaml("core-5", pr=5, head_ref="feat/five", comments=(BACKLOG,)),
        ]
        self.write(POLICY_FILES[0], manifest_text(*blocks))
        self.write(
            POLICY_FILES[1],
            guard_text(
                {"core-1", "core-2", "core-3", "core-4", "core-5"},
                {"core-1", "core-2", "core-3", "core-5"},
                asserts={"core-1": True, "core-2": True, "core-3": True},
                alias_asserts=alias_asserts,
                total=5,
                enabled_sum=4,
            ),
        )
        self.route_pr(1, pull(1, head_ref="feat/one"))
        self.route_pr(
            2,
            pull(
                2,
                head_ref="feat/two",
                state="closed",
                merged_at=MERGED_AT,
                closed_at=MERGED_AT,
                merge_commit_sha=MERGE_SHA,
            ),
        )
        self.route_pr(
            3, pull(3, head_ref="feat/three", state="closed", closed_at=CLOSED_AT)
        )
        self.route_pr(
            5,
            pull(
                5,
                head_ref="feat/five",
                state="closed",
                merged_at=MERGED_AT,
                closed_at=MERGED_AT,
                merge_commit_sha=MERGE_SHA,
            ),
        )
        self.route_self_pr()
        self.git("add", ".")
        self.git("commit", "-q", "-m", "fixture")
        self.git("remote", "add", "origin", str(self.origin))
        self.git("push", "-q", "-u", "origin", "main")

    def run_cleanup(self, *, dry_run: bool = False, pause: str = "false") -> cc.CleanupRun:
        return cc.run_cleanup(
            runner=self.runner,
            root=self.root,
            read_client=self.reader,
            pause_value=pause,
            dry_run=dry_run,
            out=self.out.append,
        )

    def git_calls(self) -> list[list[str]]:
        return [call for call in self.runner.calls if call[0] == "git"]

    def gh_mutations(self) -> list[list[str]]:
        return [
            call
            for call in self.runner.calls
            if call[0] == "gh" and call[1:3] != ["pr", "list"]
        ]


# --------------------------------------------------------------------- tests
class CleanupCandidatesTest(ChannelCleanupCase):
    def test_candidates_are_only_dead_channels(self) -> None:
        """merged/closed -- цели; open, disabled и backlog не трогаются."""
        self.fixture()
        result = self.run_cleanup(dry_run=True)
        self.assertEqual(result.status, "dry-run")
        self.assertEqual(set(result.channels), {"core-2", "core-3"})

    def test_open_pr_is_not_disabled(self) -> None:
        self.fixture()
        before = self.block_text("core-1")
        self.run_cleanup()
        self.assertEqual(self.block_text("core-1"), before)
        policies = cg.PolicyManifest(self.manifest_path()).policies()
        self.assertTrue(policies["core-1"].enabled)
        self.assertFalse(policies["core-2"].enabled)
        self.assertFalse(policies["core-3"].enabled)

    def test_disabled_audit_records_are_not_touched(self) -> None:
        self.fixture()
        before = self.block_text("core-4")
        self.run_cleanup()
        self.assertEqual(self.block_text("core-4"), before)
        # Disabled-запись не читается из API вообще (никакого GET PR #4).
        self.assertNotIn(f"/repos/{CORE}/pulls/4", self.reader.calls)

    def test_backlog_marker_keeps_channel_enabled(self) -> None:
        self.fixture()
        result = self.run_cleanup()
        self.assertNotIn("core-5", result.channels)
        self.assertTrue(
            cg.PolicyManifest(self.manifest_path()).policies()["core-5"].enabled
        )
        self.assertIn(
            "W-BACKLOG", [finding.code for finding in result.findings]
        )

    def test_merged_channel_gets_audit_comment(self) -> None:
        self.fixture()
        self.run_cleanup()
        text = self.manifest_path().read_text(encoding="utf-8")
        self.assertIn(
            f"    # Disabled: PR #2 merged as {MERGE_SHA} on 2026-12-20; "
            "kept for audit record.",
            text,
        )
        self.assertIn(
            "    # Disabled: PR #3 closed without merge on 2026-12-21; "
            "kept for audit.",
            text,
        )


class PauseTest(ChannelCleanupCase):
    def test_paused_is_noop(self) -> None:
        self.fixture()
        before = (self.manifest_path().read_bytes(), self.guard_path().read_bytes())
        result = self.run_cleanup(pause="true")
        self.assertEqual(result.status, "noop")
        self.assertIn("HARNESS_PAUSED", result.reason)
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.reader.calls, [])
        self.assertEqual(
            (self.manifest_path().read_bytes(), self.guard_path().read_bytes()),
            before,
        )

    def test_unknown_pause_fails_closed(self) -> None:
        self.fixture()
        for value in ("", "maybe", "1"):
            with self.subTest(value=value):
                with self.assertRaises(cc.ChannelCleanupError):
                    self.run_cleanup(pause=value)
        self.assertEqual(self.runner.calls, [])


class NoopTest(ChannelCleanupCase):
    def test_nothing_to_clean_makes_no_pr(self) -> None:
        self.fixture()
        self.route_pr(2, pull(2, head_ref="feat/two"))
        self.route_pr(3, pull(3, head_ref="feat/three"))
        self.route_pr(5, pull(5, head_ref="feat/five"))
        result = self.run_cleanup()
        self.assertEqual(result.status, "noop")
        self.assertIn("нечего чистить", result.reason)
        self.assertEqual(self.git_calls(), [])
        self.assertEqual(self.gh_mutations(), [])

    def test_empty_diff_after_checkout_makes_no_pr(self) -> None:
        """origin/main уже содержит disable: запись -- no-op, PR не создаётся."""
        self.fixture()
        self.git("checkout", "-q", "-b", "race")
        manifest = cg.PolicyManifest(self.manifest_path())
        text = manifest.with_disabled("core-2", "    # Disabled: race fixture.")
        text = cg.PolicyManifest.from_text(text, self.manifest_path()).with_disabled(
            "core-3", "    # Disabled: race fixture."
        )
        self.write(POLICY_FILES[0], text)
        guard_source = cg.GuardTest(self.guard_path()).text or ""
        for channel_id in ("core-2", "core-3"):
            guard_source = cg.guard_remove_id(
                guard_source, cg.ENABLED_GUARD_TEST, channel_id
            )
        guard_source = cg.guard_bump_counts(guard_source, 0, -2)
        self.write(POLICY_FILES[1], guard_source)
        self.git("add", ".")
        self.git("commit", "-q", "-m", "race: dead channels already disabled")
        self.git("push", "-q", "origin", "race:main")
        self.git("checkout", "-q", "main")
        result = self.run_cleanup()
        self.assertEqual(result.status, "noop")
        self.assertIn("идемпотентность", result.reason)
        self.assertEqual(
            [call for call in self.git_calls() if call[:2] == ["git", "push"]], []
        )
        self.assertEqual(self.gh_mutations(), [])


class WriteFlowTest(ChannelCleanupCase):
    def test_dry_run_writes_nothing(self) -> None:
        self.fixture()
        before = (self.manifest_path().read_bytes(), self.guard_path().read_bytes())
        result = self.run_cleanup(dry_run=True)
        self.assertEqual(result.status, "dry-run")
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(
            (self.manifest_path().read_bytes(), self.guard_path().read_bytes()),
            before,
        )

    def test_exact_set_guard_is_recalculated(self) -> None:
        self.fixture()
        self.run_cleanup()
        guard = cg.GuardTest(self.guard_path())
        self.assertEqual(
            guard.literal_ids(cg.ENABLED_GUARD_TEST),
            {"core-1", "core-5", f"fah-manage-settings-{SELF_PR}"},
        )
        text = self.guard_path().read_text(encoding="utf-8")
        self.assertIn('self.assertFalse(POLICIES["core-2"].enabled)', text)
        self.assertIn('self.assertFalse(POLICIES["core-3"].enabled)', text)
        # Счётчики: 5 каналов - 2 disable + 1 self = 6 блоков, 3 enabled.
        self.assertIn("len(POLICIES), 6)", text)
        self.assertIn("if policy.enabled),\n            3,", text)

    def test_alias_asserts_are_flipped_in_the_same_cleanup(self) -> None:
        """Точечные assert'ы alias-формы правятся тем же прогоном, что и агрегаты."""
        self.fixture(
            alias_asserts={"core-1": True, "core-2": True, "core-3": True}
        )
        self.run_cleanup()
        text = self.guard_path().read_text(encoding="utf-8")
        # Выключаемые каналы: assertTrue(alias.enabled) -> assertFalse.
        self.assertIn("self.assertFalse(alias_core_2.enabled)", text)
        self.assertIn("self.assertFalse(alias_core_3.enabled)", text)
        # Живой канал (open PR) не тронут.
        self.assertIn("self.assertTrue(alias_core_1.enabled)", text)
        compile(text, "<guard>", "exec")
        # Идемпотентность: повторная правка ничего не меняет.
        self.assertEqual(cg.guard_set_assert(text, "core-2", False), text)

    def test_stale_point_assert_blocks_write_and_reverts(self) -> None:
        """Не переписанный assert = отказ до PR и откат файлов (fail-closed)."""
        self.fixture(alias_asserts={"core-2": True})
        before = (self.manifest_path().read_bytes(), self.guard_path().read_bytes())
        with mock.patch.object(
            cg, "guard_set_asserts", side_effect=lambda text, expected: text
        ):
            with self.assertRaises(cg.ChannelGenError):
                self.run_cleanup()
        self.assertEqual(
            (self.manifest_path().read_bytes(), self.guard_path().read_bytes()),
            before,
        )
        self.assertEqual(self.runner.prs, [])

    def test_self_channel_matches_merger_shape(self) -> None:
        self.fixture()
        result = self.run_cleanup()
        self.assertEqual(result.status, "opened")
        policies = cg.PolicyManifest(self.manifest_path()).policies()
        channel_id = f"fah-manage-settings-{SELF_PR}"
        self.assertIn(channel_id, policies)
        self_channel = policies[channel_id]
        self.assertTrue(self_channel.enabled)
        self.assertEqual(self_channel.repository, SELF)
        self.assertEqual(self_channel.base_ref, "main")
        self.assertEqual(self_channel.head_ref, cc.CLEANUP_BRANCH)
        self.assertEqual(self_channel.pr, SELF_PR)
        self.assertEqual(self_channel.native_checks, ("test",))
        self.assertEqual(
            tuple(sorted(self_channel.allowed_paths or ())), tuple(sorted(POLICY_FILES))
        )
        # Self-канал -- последний блок манифеста.
        blocks = cg.PolicyManifest(self.manifest_path()).blocks
        self.assertEqual(blocks[-1].channel_id, channel_id)

    def test_pr_body_has_audit_table_and_marker(self) -> None:
        self.fixture()
        result = self.run_cleanup()
        self.assertEqual(len(self.runner.prs), 1)
        pr = self.runner.prs[0]
        self.assertEqual(pr["number"], result.pr)
        self.assertTrue(pr["title"].startswith(cc.CLEANUP_MARKER))
        self.assertIn("| `core-2` | `free-autonomy-harness/fah-core#2` | disable |", pr["body"])
        self.assertIn("| `core-3` |", pr["body"])
        self.assertNotIn("| `core-1` |", pr["body"])
        self.assertIn(f"`fah-manage-settings-{SELF_PR}`", pr["body"])
        self.assertEqual(cc.recorded_channels(pr["body"]), {"core-2", "core-3"})

    def test_idempotent_second_run_is_noop(self) -> None:
        self.fixture()
        first = self.run_cleanup()
        self.assertEqual(first.status, "opened")
        self.git("checkout", "-q", "main")
        calls_before = len(self.runner.calls)
        second = self.run_cleanup()
        self.assertEqual(second.status, "noop")
        self.assertIn("уже открыт", second.reason)
        new_calls = self.runner.calls[calls_before:]
        self.assertEqual([call for call in new_calls if call[0] == "git"], [])
        self.assertEqual(
            [call for call in new_calls if call[0] == "gh" and call[1:3] != ["pr", "list"]],
            [],
        )

    def test_existing_pr_with_new_set_is_updated(self) -> None:
        self.fixture()
        first = self.run_cleanup()
        self.git("checkout", "-q", "main")
        # Новый мёртвый канал в main: набор целей меняется.
        manifest = cg.PolicyManifest(self.manifest_path())
        self.write(
            POLICY_FILES[0],
            manifest.with_appended_block(
                channel_yaml("core-6", pr=6, head_ref="feat/six")
            ),
        )
        guard = cg.GuardTest(self.guard_path())
        guard_source = guard.add_id(cg.ID_GUARD_TEST, "core-6")
        guard_source = cg.guard_add_id(
            guard_source, cg.ENABLED_GUARD_TEST, "core-6"
        )
        guard_source = cg.guard_bump_counts(guard_source, 1, 1)
        self.write(POLICY_FILES[1], guard_source)
        self.route_pr(
            6,
            pull(
                6,
                head_ref="feat/six",
                state="closed",
                merged_at=MERGED_AT,
                closed_at=MERGED_AT,
                merge_commit_sha=MERGE_SHA,
            ),
        )
        self.git("add", ".")
        self.git("commit", "-q", "-m", "new merged channel")
        self.git("push", "-q", "origin", "main")
        calls_before = len(self.runner.calls)
        second = self.run_cleanup()
        self.assertEqual(second.status, "updated")
        self.assertEqual(second.pr, first.pr)
        new_calls = self.runner.calls[calls_before:]
        pushes = [
            call
            for call in new_calls
            if call[:2] == ["git", "push"]
            and any(arg.startswith("--force-with-lease=") for arg in call)
        ]
        self.assertTrue(pushes, "обновление ветки должно быть force-with-lease push")
        lease = next(
            arg for arg in pushes[0] if arg.startswith("--force-with-lease=")
        )
        # Явный lease: ветка и exact SHA, а не молчаливое доверие tracking-ref.
        self.assertRegex(
            lease, rf"^--force-with-lease={re.escape(cc.CLEANUP_BRANCH)}:[0-9a-f]{{40}}$"
        )
        self.assertEqual(
            cc.recorded_channels(self.runner.prs[0]["body"]),
            {"core-2", "core-3", "core-6"},
        )

    def test_force_push_lease_blocks_stale_clobber(self) -> None:
        """Устаревший tracking-ref не может затереть чужой push."""
        self.fixture()
        self.run_cleanup()
        self.git("checkout", "-q", "main")
        self.git("fetch", "-q", "origin", cc.CLEANUP_BRANCH)
        stale = self.git(
            "rev-parse", f"refs/remotes/origin/{cc.CLEANUP_BRANCH}"
        ).stdout.strip()
        # Кто-то ещё двигает remote-ветку; локально мы этого ещё не видели.
        other = self.tmp / "other"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(other)], check=True)
        for args in (
            ("config", "user.name", "Other"),
            ("config", "user.email", "other@example.invalid"),
            ("checkout", "-q", cc.CLEANUP_BRANCH),
        ):
            subprocess.run(["git", *args], cwd=other, check=True, capture_output=True)
        (other / "moved.txt").write_text("moved\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=other, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "moved"], cwd=other, check=True)
        subprocess.run(["git", "push", "-q", "origin", cc.CLEANUP_BRANCH], cwd=other, check=True)
        moved = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=other,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        self.assertNotEqual(moved, stale)
        with self.assertRaises(cc.ChannelCleanupError):
            cc._push_branch(self.runner, self.root, cc.CLEANUP_BRANCH, force=True)
        remote = subprocess.run(
            ["git", "ls-remote", "--heads", str(self.origin), cc.CLEANUP_BRANCH],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        self.assertIn(moved, remote, "чужой push не должен быть затёрт")
        self.assertNotIn(stale, remote)

    def test_race_uses_written_set_for_title_and_marker(self) -> None:
        """origin/main уже содержит часть disable: title/marker -- written."""
        self.fixture()
        self.git("checkout", "-q", "-b", "race")
        manifest = cg.PolicyManifest(self.manifest_path())
        self.write(
            POLICY_FILES[0],
            manifest.with_disabled("core-2", "    # Disabled: race fixture."),
        )
        guard_source = cg.guard_remove_id(
            cg.GuardTest(self.guard_path()).text or "",
            cg.ENABLED_GUARD_TEST,
            "core-2",
        )
        guard_source = cg.guard_set_assert(guard_source, "core-2", False)
        guard_source = cg.guard_bump_counts(guard_source, 0, -1)
        self.write(POLICY_FILES[1], guard_source)
        self.git("add", ".")
        self.git("commit", "-q", "-m", "race: core-2 already disabled")
        self.git("push", "-q", "origin", "race:main")
        self.git("checkout", "-q", "main")

        result = self.run_cleanup()
        self.assertEqual(result.status, "opened")
        # dry-run видел {core-2, core-3}, записался только core-3.
        self.assertEqual(set(result.channels), {"core-3"})
        pr = self.runner.prs[0]
        self.assertIn("disable 1 dead channel(s)", pr["title"])
        self.assertEqual(cc.recorded_channels(pr["body"]), {"core-3"})
        # Следующий прогон со свежим main -- уже no-op (маркер не завышен).
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--ff-only", "origin/main")
        calls_before = len(self.runner.calls)
        second = self.run_cleanup()
        self.assertEqual(second.status, "noop")
        self.assertEqual(
            [call for call in self.runner.calls[calls_before:] if call[0] == "git"],
            [],
        )

    def test_fork_pr_with_same_branch_name_is_not_accepted(self) -> None:
        """Fork-PR с тем же именем ветки/маркером -- не PR автоматики."""
        self.fixture()
        fork = {
            "number": 900,
            "title": f"{cc.CLEANUP_MARKER} fork copy",
            "headRefName": cc.CLEANUP_BRANCH,
            "headRepositoryOwner": {"login": "someone-else"},
            "isCrossRepository": True,
            "body": cc.body_marker(["core-2", "core-3"]),
        }
        self.runner.prs.append(fork)
        result = self.run_cleanup()
        self.assertEqual(result.status, "opened")
        self.assertEqual(fork["body"], cc.body_marker(["core-2", "core-3"]))
        self.assertEqual(len(self.runner.prs), 2)
        ours = next(pr for pr in self.runner.prs if pr["number"] == result.pr)
        self.assertEqual(ours["headRefName"], cc.CLEANUP_BRANCH)
        self.assertFalse(ours["isCrossRepository"])

    def test_api_error_fails_closed(self) -> None:
        self.fixture()
        before = (self.manifest_path().read_bytes(), self.guard_path().read_bytes())
        self.reader.route(
            f"/repos/{CORE}/pulls/2",
            GitHubError(500, "boom", f"/repos/{CORE}/pulls/2"),
        )
        with self.assertRaises(GitHubError):
            self.run_cleanup()
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(
            (self.manifest_path().read_bytes(), self.guard_path().read_bytes()),
            before,
        )


class ChannelCleanupWorkflowTest(unittest.TestCase):
    """Форма workflow: schedule + dispatch, ref-guard, pause, dry-run default."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.path = ROOT / ".github" / "workflows" / "channel-cleanup.yml"
        cls.doc = yaml.safe_load(cls.path.read_text(encoding="utf-8")) or {}
        cls.triggers = cls.doc.get(True, cls.doc.get("on")) or {}
        cls.job = (cls.doc.get("jobs") or {})["cleanup"]

    def steps(self) -> list[dict]:
        return [step for step in (self.job.get("steps") or []) if isinstance(step, dict)]

    def test_triggers_schedule_and_dispatch(self) -> None:
        self.assertEqual(set(self.triggers), {"schedule", "workflow_dispatch"})

    def test_dispatch_defaults_to_dry_run(self) -> None:
        inputs = self.triggers["workflow_dispatch"]["inputs"]
        self.assertEqual(inputs["dry_run"]["default"], "true")
        run = next(
            str(step.get("run") or "")
            for step in self.steps()
            if "channel_cleanup.py" in str(step.get("run") or "")
        )
        self.assertIn("--dry-run", run)
        self.assertIn('DRY_RUN_INPUT:-true', run)

    def test_secret_job_has_ref_guard(self) -> None:
        # GitHub допускает обе формы записи if:; сравниваем нормализованный вид.
        guard = str(self.job.get("if") or "").strip()
        if guard.startswith("${{") and guard.endswith("}}"):
            guard = guard[3:-2].strip()
        self.assertEqual(
            guard,
            "github.event_name != 'workflow_dispatch' || github.ref == 'refs/heads/main'",
        )

    def test_pause_is_passed_and_script_invoked(self) -> None:
        step = next(
            step
            for step in self.steps()
            if "channel_cleanup.py" in str(step.get("run") or "")
        )
        env = step.get("env") or {}
        self.assertIn("vars.HARNESS_PAUSED", str(env.get("HARNESS_PAUSED") or ""))
        self.assertIn("APP_TOKEN", env)
        self.assertIn("GH_TOKEN", env)

    def test_app_token_is_scoped_to_this_repo(self) -> None:
        app = next(
            step
            for step in self.steps()
            if str(step.get("uses") or "").startswith("actions/create-github-app-token@")
        )
        with_ = app.get("with") or {}
        self.assertEqual(str(with_.get("repositories") or ""), "fah-manage-settings")
        self.assertEqual(with_.get("permission-contents"), "write")
        self.assertEqual(with_.get("permission-pull-requests"), "write")


if __name__ == "__main__":
    unittest.main()


class BoundedReadsTest(unittest.TestCase):
    """Bounded чтение gh JSON и маркера тела PR (fail-closed)."""

    def test_recorded_channels_at_marker_limit_parses(self) -> None:
        base = cc.body_marker(["core-2", "core-3"])
        prefix = "<!-- channel-cleanup: "
        suffix = " -->"
        pad = cc.MAX_CLEANUP_MARKER_BYTES - len(base.encode("utf-8"))
        self.assertGreater(pad, 0)
        # Дополняем пробелами внутри JSON-объекта — валидный JSON на лимите.
        padded = (
            prefix
            + '{"channels":["core-2","core-3"]' + " " * pad + "}"
            + suffix
        )
        self.assertLessEqual(
            len(padded.encode("utf-8")), cc.MAX_CLEANUP_BODY_BYTES
        )
        self.assertEqual(len(padded.encode("utf-8")), len(base.encode("utf-8")) + pad)
        self.assertEqual(cc.recorded_channels(padded), {"core-2", "core-3"})

    def test_oversized_body_or_marker_is_rejected_as_broken(self) -> None:
        marker = cc.body_marker(["core-2"])
        self.assertIsNone(
            cc.recorded_channels(marker + " " * cc.MAX_CLEANUP_BODY_BYTES)
        )
        big_marker = (
            "<!-- channel-cleanup: {"
            + " " * cc.MAX_CLEANUP_MARKER_BYTES
            + '"channels":["core-2"]} -->'
        )
        self.assertIsNone(cc.recorded_channels(big_marker))

    def test_list_open_prs_oversized_output_fails_closed(self) -> None:
        class Runner:
            def run(self, argv, *, cwd=None, check=False):
                return ac.CommandResult(0, "[]" + " " * cc.MAX_CLEANUP_GH_JSON_BYTES)

        with self.assertRaises(cc.ChannelCleanupError) as ctx:
            cc.list_open_prs(Runner(), Path("."))
        self.assertIn("gh pr list: не JSON", str(ctx.exception))
        self.assertIn("too large", str(ctx.exception))

    def test_list_open_prs_at_limit_parses(self) -> None:
        payload = json.dumps([{"number": 1}])
        pad = cc.MAX_CLEANUP_GH_JSON_BYTES - len(payload)
        padded = payload + " " * pad
        self.assertEqual(len(padded), cc.MAX_CLEANUP_GH_JSON_BYTES)

        class Runner:
            def run(self, argv, *, cwd=None, check=False):
                return ac.CommandResult(0, padded)

        self.assertEqual(cc.list_open_prs(Runner(), Path(".")), [{"number": 1}])
