"""Тесты ``auto_channel`` (T133(2): каналы создаёт харнес сам).

Контракт: merge-train read-only и только предлагает policy-драфт; этот
скрипт -- исполняющая часть отдельного workflow'а.  Из artifact'а берутся
только строго валидированные данные (channel id, owner/repo, exact SHA, ref,
пути); тексты не исполняются.  Применение: live head обязан совпасть с
proposal'ом, дубль policy-PR/ветки -> skip, ``channel_gen add`` -> offline
strict gate -> PR -> ``channel_gen self`` (self-канал добавляется ПОСЛЕДНИМ
блоком) -> снова offline strict gate.  Токены не печатаются и не попадают в
argv.
"""
from __future__ import annotations

import json
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import auto_channel as ac  # noqa: E402
import channel_gen as cg  # noqa: E402
import manual_dev_merge as mdm  # noqa: E402
from gh import GitHubError  # noqa: E402

SOURCE_REPO = "free-autonomy-harness/fah-shell"
SOURCE_PR = 5
SOURCE_SHA = "a" * 40
OTHER_SHA = "b" * 40
BASE_SHA = "c" * 40
SELF_PR = 42
SELF_SHA = "e" * 40
NATIVE_APP_ID = 15368


# --------------------------------------------------------------------- fakes
class FakeReadGH:
    """GET-only двойник с prefix-маршрутами (как gh.GitHub.get)."""

    def __init__(self) -> None:
        self._routes: list[tuple[str, object]] = []
        self.calls: list[str] = []

    def route(self, prefix: str, payload: object) -> "FakeReadGH":
        self._routes = [(p, v) for p, v in self._routes if p != prefix]
        self._routes.append((prefix, payload))
        return self

    def get(self, path: str):
        self.calls.append(path)
        for prefix, payload in self._routes:
            if path.startswith(prefix):
                return payload(path) if callable(payload) else payload
        raise GitHubError(404, f"no fake route for {path}", path)


class SplitRunner:
    """``git`` -- реальный subprocess в temp-репо; ``gh`` -- канонированные ответы."""

    def __init__(
        self,
        *,
        open_prs: list[dict] | None = None,
        fail_pr_create: bool = False,
    ) -> None:
        self.calls: list[list[str]] = []
        self.open_prs = open_prs or []
        self.fail_pr_create = fail_pr_create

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
            raise ac.AutoChannelError(
                f"command failed ({result.returncode}): "
                f"{(result.stderr or result.stdout).strip()[:200]}"
            )
        return result

    def _gh(self, argv: list[str]) -> ac.CommandResult:
        if argv[1:3] == ["pr", "list"]:
            return ac.CommandResult(0, json.dumps(self.open_prs))
        if argv[1:3] == ["pr", "create"]:
            if self.fail_pr_create:
                return ac.CommandResult(1, "", "boom")
            return ac.CommandResult(0, "https://example.test/pull/42\n")
        if argv[1:3] == ["pr", "view"]:
            return ac.CommandResult(
                0, json.dumps({"number": SELF_PR, "url": "https://example.test/pull/42"})
            )
        if argv[1:3] == ["pr", "edit"]:
            return ac.CommandResult(0, "https://example.test/pull/42\n")
        raise AssertionError(f"unexpected gh call: {argv}")


# ----------------------------------------------------------------- fixtures
def channel_block(
    channel_id: str,
    *,
    repo: str,
    pr: int,
    head_ref: str,
    native: str = "[unit, parity]",
    paths: tuple[str, ...] = ("src/a.py",),
) -> str:
    lines = [
        f"  {channel_id}:",
        "    enabled: true",
        f"    repository: {repo}",
        "    base_ref: main",
        f"    head_ref: {head_ref}",
        f"    pr: {pr}",
        f"    native_checks: {native}",
        "    issue: null",
        "    issue_repo: null",
        "    allowed_paths:",
    ]
    lines.extend(f"      - {path}" for path in paths)
    return "\n".join(lines)


def manifest_text(*blocks: str) -> str:
    return (
        "version: 1\nowner: free-autonomy-harness\nchannels:\n"
        + "\n\n".join(blocks)
        + "\n"
    )


def guard_fixture(ids: set[str], enabled: set[str]) -> str:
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
        self.assertEqual(len(POLICIES), {len(ids)})
        self.assertEqual(
            set(POLICIES),
            {{
{id_lines}
            }},
        )
'''


def native_run(name: str, sha: str) -> dict:
    return {
        "id": {"unit": 11, "parity": 12, "test": 13}.get(name, 10),
        "name": name,
        "head_sha": sha,
        "status": "completed",
        "conclusion": "success",
        "app": {"id": NATIVE_APP_ID},
    }


def proposal_dict(**overrides) -> dict:
    data = {
        "channel_id": "fah-shell-5",
        "repository": SOURCE_REPO,
        "pr": SOURCE_PR,
        "head_ref": "feat/new",
        "head_sha": SOURCE_SHA,
        "native_checks": ["unit", "parity"],
        "allowed_paths": ["src/a.py", "src/b.py"],
        "review_run_id": 100,
        "manifest_text": "version: 1\n",
        "guard_text": "guard",
        "pr_title": (
            "[auto-channel] fah-shell-5: policy для "
            "free-autonomy-harness/fah-shell#5"
        ),
        "pr_body": "body",
    }
    data.update(overrides)
    return data


def plan_with(*proposals: dict) -> dict:
    return {
        "auto_channels": {
            "enabled": True,
            "proposed": list(proposals),
            "skipped": [],
        }
    }


# ------------------------------------------------------------------ extract
class ExtractTest(unittest.TestCase):
    def test_valid_proposal_round_trips(self) -> None:
        proposals = ac.extract_proposals(plan_with(proposal_dict()))
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0].channel_id, "fah-shell-5")
        self.assertEqual(proposals[0].head_sha, SOURCE_SHA)

    def test_flag_off_or_absent_gives_empty(self) -> None:
        self.assertEqual(ac.extract_proposals({}), [])
        self.assertEqual(
            ac.extract_proposals({"auto_channels": {"enabled": False, "proposed": [{}]}}),
            [],
        )

    def test_invalid_fields_are_rejected(self) -> None:
        cases = [
            proposal_dict(channel_id="bad id!"),
            proposal_dict(head_sha="not-a-sha"),
            proposal_dict(pr=0),
            proposal_dict(repository="fah-shell"),
            proposal_dict(allowed_paths=[]),
            proposal_dict(allowed_paths=["../escape"]),
            proposal_dict(manifest_text=""),
            proposal_dict(pr_title="not a marker"),
        ]
        for raw in cases:
            with self.subTest(raw=raw.get("channel_id")):
                with self.assertRaises(ac.AutoChannelError):
                    ac.extract_proposals(plan_with(raw))

    def test_duplicate_channel_ids_are_rejected(self) -> None:
        with self.assertRaises(ac.AutoChannelError):
            ac.extract_proposals(plan_with(proposal_dict(), proposal_dict()))

    def test_main_extract_writes_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan_path = Path(tmp) / "plan.json"
            out_path = Path(tmp) / "out.json"
            plan_path.write_text(json.dumps(plan_with(proposal_dict())), encoding="utf-8")
            code = ac.main(
                ["extract", "--plan", str(plan_path), "--out", str(out_path)]
            )
            self.assertEqual(code, 0)
            data = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(data[0]["channel_id"], "fah-shell-5")


# -------------------------------------------------------------------- apply
class ApplyTest(unittest.TestCase):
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
        self.git("config", "user.email", "test@example.com")
        (self.root / "manual-dev-channels.yml").write_text(
            manifest_text(
                channel_block(
                    "fah-shell-1",
                    repo=SOURCE_REPO,
                    pr=1,
                    head_ref="feat/existing",
                )
            ),
            encoding="utf-8",
        )
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_manual_dev_merge.py").write_text(
            guard_fixture({"fah-shell-1"}, {"fah-shell-1"}), encoding="utf-8"
        )
        self.git("add", ".")
        self.git("commit", "-q", "-m", "init")
        self.git("remote", "add", "origin", str(self.origin))
        self.git("push", "-q", "-u", "origin", "main")
        self.branch = f"auto/channel/fah-shell-5-{SOURCE_SHA[:12]}"
        self.reader = FakeReadGH()
        self.route_source_pull()
        self.route_self_pull()
        self.out: list[str] = []

    def git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", *args],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
        )

    def route_source_pull(
        self,
        *,
        number: int = SOURCE_PR,
        head_ref: str = "feat/new",
        files: tuple[str, ...] = ("src/a.py", "src/b.py"),
        head_sha: str = SOURCE_SHA,
    ) -> None:
        repo = SOURCE_REPO
        self.reader.route(
            f"/repos/{repo}/pulls/{number}/files",
            [{"filename": name, "status": "modified"} for name in files],
        )
        self.reader.route(
            f"/repos/{repo}/pulls/{number}",
            {
                "number": number,
                "state": "open",
                "draft": False,
                "merged": False,
                "merged_at": None,
                "mergeable": True,
                "mergeable_state": "clean",
                "base": {
                    "ref": "main",
                    "sha": BASE_SHA,
                    "repo": {"full_name": repo},
                },
                "head": {
                    "ref": head_ref,
                    "sha": head_sha,
                    "repo": {"full_name": repo},
                },
                "title": "Source PR",
                "body": "Source body",
                "changed_files": len(files),
                "issue": None,
            },
        )

        def checks(path: str) -> dict:
            name = (parse_qs(urlparse(path).query).get("check_name") or [""])[0]
            runs = {
                "unit": [native_run("unit", SOURCE_SHA)],
                "parity": [native_run("parity", SOURCE_SHA)],
            }
            if name:
                return {"check_runs": runs.get(name, [])}
            return {"check_runs": [run for group in runs.values() for run in group]}

        self.reader.route(f"/repos/{repo}/commits/{SOURCE_SHA}/check-runs", checks)

    def route_self_pull(self) -> None:
        repo = cg.SELF_REPO
        files = [
            {"filename": "manual-dev-channels.yml", "status": "modified"},
            {"filename": "tests/test_manual_dev_merge.py", "status": "modified"},
        ]
        self.reader.route(f"/repos/{repo}/pulls/{SELF_PR}/files", files)
        self.reader.route(
            f"/repos/{repo}/pulls/{SELF_PR}",
            {
                "number": SELF_PR,
                "state": "open",
                "draft": False,
                "merged": False,
                "merged_at": None,
                "mergeable": True,
                "mergeable_state": "clean",
                "base": {
                    "ref": "main",
                    "sha": BASE_SHA,
                    "repo": {"full_name": repo},
                },
                "head": {
                    "ref": self.branch,
                    "sha": SELF_SHA,
                    "repo": {"full_name": repo},
                },
                "title": "policy",
                "body": "policy",
                "changed_files": 2,
            },
        )
        self.reader.route(
            f"/repos/{repo}/commits/{SELF_SHA}/check-runs",
            {"check_runs": [native_run("test", SELF_SHA)]},
        )

    def apply(
        self, runner: SplitRunner | None = None, proposal: dict | None = None
    ) -> tuple[str, SplitRunner]:
        runner = runner or SplitRunner()
        outcome = ac.apply_proposal(
            ac.Proposal.from_dict(proposal or proposal_dict()),
            runner=runner,
            root=self.root,
            read_client=self.reader,
            out=self.out.append,
        )
        return outcome, runner

    def test_apply_appends_channel_then_self_last(self) -> None:
        outcome, runner = self.apply()
        self.assertTrue(outcome.startswith("opened"), outcome)
        ids = [
            block.channel_id
            for block in cg.PolicyManifest(
                self.root / "manual-dev-channels.yml"
            ).blocks
        ]
        self.assertIn("fah-shell-5", ids)
        self.assertIn(f"fah-manage-settings-{SELF_PR}", ids)
        self.assertEqual(ids[-1], f"fah-manage-settings-{SELF_PR}")
        self.assertLess(ids.index("fah-shell-5"), ids.index(f"fah-manage-settings-{SELF_PR}"))
        guard = (self.root / "tests" / "test_manual_dev_merge.py").read_text(
            encoding="utf-8"
        )
        self.assertIn('"fah-shell-5"', guard)
        self.assertIn(f'"fah-manage-settings-{SELF_PR}"', guard)
        # История: self-канал закоммичен ПОСЛЕ обычного канала.
        log = self.git("log", "--format=%s").stdout.splitlines()
        self.assertIn("self-channel", log[0])
        self.assertGreater(
            next(i for i, line in enumerate(log) if "auto-channel" in line),
            0,
        )
        # PR создан до коммита self-канала.
        create_index = next(
            i for i, call in enumerate(runner.calls) if call[:3] == ["gh", "pr", "create"]
        )
        self_commit_index = next(
            i
            for i, call in enumerate(runner.calls)
            if call[:2] == ["git", "commit"] and "self-channel" in " ".join(call)
        )
        self.assertLess(create_index, self_commit_index)
        # Тело PR обновлено ПОСЛЕ self-коммита и описывает оба канала.
        edit_index = next(
            i for i, call in enumerate(runner.calls) if call[:3] == ["gh", "pr", "edit"]
        )
        self.assertGreater(edit_index, self_commit_index)
        edit_body = " ".join(runner.calls[edit_index])
        self.assertIn("Self-канал этого policy-PR", edit_body)
        self.assertIn(f"fah-manage-settings-{SELF_PR}", edit_body)

    def test_live_head_mismatch_skips_without_git_writes(self) -> None:
        self.route_source_pull(head_sha=OTHER_SHA)
        outcome, runner = self.apply()
        self.assertIn("skipped", outcome)
        self.assertIn("live head", outcome)
        self.assertFalse([call for call in runner.calls if call[0] == "git"])

    def test_open_policy_pr_skips_duplicate(self) -> None:
        runner = SplitRunner(
            open_prs=[
                {
                    "number": 7,
                    "title": "[auto-channel] fah-shell-5: policy",
                    "headRefName": "auto/channel/fah-shell-5-deadbeef1234",
                }
            ],
        )
        outcome, _ = self.apply(runner)
        self.assertIn("skipped", outcome)
        self.assertIn("policy-PR #7", outcome)

    def test_existing_branch_without_pr_skips(self) -> None:
        self.git("push", "-q", "origin", f"main:{self.branch}")
        outcome, _ = self.apply()
        self.assertIn("skipped", outcome)
        self.assertIn("уже существует", outcome)

    def test_failed_pr_creation_deletes_pushed_branch(self) -> None:
        with self.assertRaises(ac.AutoChannelError):
            self.apply(SplitRunner(fail_pr_create=True))
        heads = subprocess.run(
            ["git", "ls-remote", "--heads", str(self.origin), self.branch],
            capture_output=True,
            text=True,
        ).stdout
        self.assertEqual(heads.strip(), "")

    def test_noop_add_skips_without_commit(self) -> None:
        # Канал появился в main между train и apply: channel_gen.add --write
        # ничего не пишет, commit не создаётся (иначе он упал бы на пустом
        # diff) -- это skip, а не ошибка.
        self.route_source_pull(
            number=1, head_ref="feat/existing", files=("src/a.py",)
        )
        proposal = proposal_dict(
            pr=1, head_ref="feat/existing", allowed_paths=["src/a.py"]
        )
        outcome, runner = self.apply(proposal=proposal)
        self.assertIn("skipped", outcome)
        self.assertIn("no-op", outcome)
        self.assertFalse(
            [call for call in runner.calls if call[:2] == ["git", "commit"]]
        )
        self.assertFalse(
            [call for call in runner.calls if call[:2] == ["git", "push"]]
        )

    def test_main_builds_clients_from_env_when_not_injected(self) -> None:
        # env-ветка main(): без инъекции Runner получает write-токен
        # (APP_TOKEN), а GitHub-клиент -- read-токен (GH_TOKEN); значения не
        # печатаются.
        secret = "ghp_" + "y" * 24
        read_token = "read-" + secret
        write_token = "write-" + secret
        plan_path = self.tmp / "plan.json"
        plan_path.write_text(
            json.dumps(plan_with(proposal_dict())), encoding="utf-8"
        )
        stdout = io.StringIO()
        with mock.patch.dict(
            os.environ, {"GH_TOKEN": read_token, "APP_TOKEN": write_token}
        ), mock.patch.object(ac, "Runner") as runner_cls, mock.patch.object(
            ac, "GitHub"
        ) as github_cls, mock.patch.object(
            ac, "apply_proposal", return_value="opened #1"
        ) as apply_mock, mock.patch("sys.stdout", stdout):
            code = ac.main(
                [
                    "apply",
                    "--plan",
                    str(plan_path),
                    "--channel-id",
                    "fah-shell-5",
                ]
            )
        self.assertEqual(code, 0)
        runner_cls.assert_called_once_with({"GH_TOKEN": write_token})
        github_cls.assert_called_once_with(token=read_token)
        apply_mock.assert_called_once()
        self.assertNotIn(secret, stdout.getvalue())

    def test_git_identity_defaults_set_and_explicit_kept(self) -> None:
        env: dict[str, str] = {}
        ac._ensure_git_identity(env)
        self.assertEqual(env["GIT_AUTHOR_NAME"], ac.GIT_IDENTITY_NAME)
        self.assertEqual(env["GIT_AUTHOR_EMAIL"], ac.GIT_IDENTITY_EMAIL)
        self.assertEqual(env["GIT_COMMITTER_NAME"], ac.GIT_IDENTITY_NAME)
        self.assertEqual(env["GIT_COMMITTER_EMAIL"], ac.GIT_IDENTITY_EMAIL)
        explicit = {
            "GIT_AUTHOR_NAME": "custom",
            "GIT_AUTHOR_EMAIL": "custom@example.invalid",
        }
        ac._ensure_git_identity(explicit)
        self.assertEqual(explicit["GIT_AUTHOR_NAME"], "custom")
        self.assertEqual(explicit["GIT_AUTHOR_EMAIL"], "custom@example.invalid")
        self.assertEqual(explicit["GIT_COMMITTER_NAME"], ac.GIT_IDENTITY_NAME)

    def test_tokens_are_never_printed_or_passed_in_argv(self) -> None:
        secret = "ghp_" + "x" * 24
        with mock.patch.dict(
            os.environ, {"GH_TOKEN": secret, "APP_TOKEN": secret}
        ):
            _outcome, runner = self.apply()
        self.assertNotIn(secret, "\n".join(self.out))
        self.assertNotIn(secret, json.dumps(runner.calls))


if __name__ == "__main__":
    unittest.main()
