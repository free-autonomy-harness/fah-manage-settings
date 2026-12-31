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

import contextlib
import io
import json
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
import merge_train as mt  # noqa: E402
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
        # Review-fix ledger-комментарии исходных PR: без явного маршрута --
        # пусто (прогонов review-fix нет, гейт не блокирует).
        self.issue_comments: list[dict] = []

    def route(self, prefix: str, payload: object) -> "FakeReadGH":
        self._routes = [(p, v) for p, v in self._routes if p != prefix]
        self._routes.append((prefix, payload))
        return self

    def get(self, path: str):
        self.calls.append(path)
        if path.endswith("/comments"):
            return list(self.issue_comments)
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
        created_pr: int = SELF_PR,
    ) -> None:
        self.calls: list[list[str]] = []
        self.open_prs = open_prs or []
        self.fail_pr_create = fail_pr_create
        self.created_pr = created_pr
        self.comments: list[tuple[int, str]] = []
        self.closed: list[int] = []
        self.edited: list[tuple[int, str]] = []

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
                0,
                json.dumps(
                    {
                        "number": self.created_pr,
                        "url": f"https://example.test/pull/{self.created_pr}",
                    }
                ),
            )
        if argv[1:3] == ["pr", "edit"]:
            body = argv[argv.index("--body") + 1] if "--body" in argv else ""
            self.edited.append((int(argv[3]), body))
            return ac.CommandResult(0, "https://example.test/pull/42\n")
        if argv[1:3] == ["pr", "comment"]:
            body = argv[argv.index("--body") + 1] if "--body" in argv else ""
            self.comments.append((int(argv[3]), body))
            return ac.CommandResult(0, "")
        if argv[1:3] == ["pr", "close"]:
            self.closed.append(int(argv[3]))
            return ac.CommandResult(0, "")
        raise AssertionError(f"unexpected gh call: {argv}")

    def count(self, *prefix: str) -> int:
        return sum(1 for call in self.calls if call[: len(prefix)] == list(prefix))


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


    def test_main_plan_oversized_fails_closed(self) -> None:
        # Кап плана = писательский MAX_ARTIFACT_BYTES merge_train (16 MiB),
        # а не канала (4 MiB): план на ~800 decisions уже превышает 4 MiB
        # (live-кейс 31.12) -- oversized только за пределами 16 MiB.
        with tempfile.TemporaryDirectory() as tmp:
            plan_path = Path(tmp) / "plan.json"
            plan_path.write_text(
                json.dumps(plan_with(proposal_dict()))
                + " " * (mt.MAX_ARTIFACT_BYTES + 1),
                encoding="utf-8",
            )
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = ac.main(["extract", "--plan", str(plan_path)])
            self.assertEqual(code, 2)
            self.assertIn("plan не читается", err.getvalue())
            self.assertIn("too large", err.getvalue())

    def test_main_plan_between_channel_and_artifact_caps_is_read(self) -> None:
        # План > 4 MiB (канал-кап), но < 16 MiB (артефакт-кап): читается.
        with tempfile.TemporaryDirectory() as tmp:
            plan_path = Path(tmp) / "plan.json"
            out_path = Path(tmp) / "out.json"
            plan_path.write_text(
                json.dumps(plan_with(proposal_dict()))
                + " " * (cg.MAX_CHANNEL_FILE_BYTES + 1024),
                encoding="utf-8",
            )
            code = ac.main(
                ["extract", "--plan", str(plan_path), "--out", str(out_path)]
            )
            self.assertEqual(code, 0)
            self.assertEqual(
                json.loads(out_path.read_text(encoding="utf-8"))[0]["channel_id"],
                "fah-shell-5",
            )

    def test_main_plan_symlink_is_followed_as_operator_input(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real.json"
            out_path = Path(tmp) / "out.json"
            real.write_text(
                json.dumps(plan_with(proposal_dict())), encoding="utf-8"
            )
            link = Path(tmp) / "plan-link.json"
            link.symlink_to(real)
            code = ac.main(
                ["extract", "--plan", str(link), "--out", str(out_path)]
            )
            self.assertEqual(code, 0)
            self.assertEqual(
                json.loads(out_path.read_text(encoding="utf-8"))[0]["channel_id"],
                "fah-shell-5",
            )

    def test_list_open_prs_oversized_output_fails_closed(self) -> None:
        class Runner:
            def run(self, argv, *, cwd=None, check=False):
                return ac.CommandResult(0, "[]" + " " * cg.MAX_GH_JSON_BYTES)

        with self.assertRaises(ac.AutoChannelError) as ctx:
            ac.list_open_prs(Runner(), Path("."))
        self.assertIn("gh pr list: не JSON", str(ctx.exception))
        self.assertIn("too large", str(ctx.exception))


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

    def test_apply_superseded_suffixed_channel_for_drifted_existing(self) -> None:
        # Proposal merge-train для PR с дрейфовавшим allowed_paths: channel_id
        # с суффиксом (fah-shell-5b), в main уже есть дрейфовавший fah-shell-5.
        # apply добавляет НОВЫЙ канал (старый не переписывается), затем self.
        drifted = channel_block(
            "fah-shell-5",
            repo=SOURCE_REPO,
            pr=SOURCE_PR,
            head_ref="feat/new",
            paths=("src/old.py",),
        )
        (self.root / "manual-dev-channels.yml").write_text(
            manifest_text(
                channel_block(
                    "fah-shell-1",
                    repo=SOURCE_REPO,
                    pr=1,
                    head_ref="feat/existing",
                ),
                drifted,
            ),
            encoding="utf-8",
        )
        (self.root / "tests" / "test_manual_dev_merge.py").write_text(
            guard_fixture(
                {"fah-shell-1", "fah-shell-5"}, {"fah-shell-1", "fah-shell-5"}
            ),
            encoding="utf-8",
        )
        self.git("add", ".")
        self.git("commit", "-q", "-m", "add drifted channel")
        self.git("push", "-q", "origin", "main")
        proposal = proposal_dict(
            channel_id="fah-shell-5b",
            allowed_paths=["src/a.py", "src/b.py"],
            pr_title=(
                "[auto-channel] fah-shell-5b: policy для "
                "free-autonomy-harness/fah-shell#5"
            ),
        )
        outcome, runner = self.apply(proposal=proposal)
        self.assertTrue(outcome.startswith("opened"), outcome)
        manifest = cg.PolicyManifest(self.root / "manual-dev-channels.yml")
        ids = [block.channel_id for block in manifest.blocks]
        self.assertIn("fah-shell-5", ids)
        self.assertIn("fah-shell-5b", ids)
        self.assertEqual(ids[-1], f"fah-manage-settings-{SELF_PR}")
        self.assertLess(ids.index("fah-shell-5b"), ids.index(f"fah-manage-settings-{SELF_PR}"))
        policies = mdm.load_policy(self.root / "manual-dev-channels.yml")
        self.assertEqual(policies["fah-shell-5"].allowed_paths, ("src/old.py",))
        self.assertEqual(
            policies["fah-shell-5b"].allowed_paths, ("src/a.py", "src/b.py")
        )
        self.assertEqual(policies["fah-shell-5b"].head_ref, "feat/new")
        guard = (self.root / "tests" / "test_manual_dev_merge.py").read_text(
            encoding="utf-8"
        )
        self.assertIn('"fah-shell-5b"', guard)
        self.assertIn(f'"fah-manage-settings-{SELF_PR}"', guard)
        # Ветка policy-PR запушена и несёт новый блок поверх дрейфовавшего.
        branch_manifest = self.git(
            "show", f"origin/{self.branch}:manual-dev-channels.yml"
        ).stdout
        self.assertIn("  fah-shell-5b:\n", branch_manifest)
        self.assertIn("  fah-shell-5:\n", branch_manifest)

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
            os.environ,
            {
                "GH_TOKEN": read_token,
                "APP_TOKEN": write_token,
                "HARNESS_PAUSED": "false",
            },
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


# ---------------------------------------------------------------- lifecycle
class LifecycleTest(unittest.TestCase):
    """Lifecycle открытых auto-channel PR (второй порядок deadlock #407)."""

    SOURCE_REPO = "free-autonomy-harness/fah-shell"
    SOURCE_PR = 9
    PR = 77
    NEW_PR = 42
    SOURCE_SHA = "a" * 40
    SELF_SHA = "d" * 40
    NEW_SHA = "e" * 40

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.origin = self.tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(self.origin)], check=True)
        self.root = self.tmp / "repo"
        self.root.mkdir()
        (self.root / "tests").mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        self.shell1 = channel_block(
            "fah-shell-1", repo=self.SOURCE_REPO, pr=1, head_ref="feat/existing"
        )
        self.shell9 = channel_block(
            f"fah-shell-{self.SOURCE_PR}",
            repo=self.SOURCE_REPO,
            pr=self.SOURCE_PR,
            head_ref="feat/new",
        )
        self.branch = (
            f"auto/channel/fah-shell-{self.SOURCE_PR}-{self.SOURCE_SHA[:12]}"
        )
        self.self77 = channel_block(
            f"fah-manage-settings-{self.PR}",
            repo=cg.SELF_REPO,
            pr=self.PR,
            head_ref=self.branch,
            native="[test]",
            paths=ac.POLICY_FILES,
        )
        self.write_policy([self.shell1], {"fah-shell-1"})
        self.git("add", ".")
        self.git("commit", "-q", "-m", "init")
        self.git("remote", "add", "origin", str(self.origin))
        self.git("push", "-q", "-u", "origin", "main")
        self.create_auto_branch()
        self.reader = FakeReadGH()
        self.route_source_pull()
        self.route_self_pull(self.PR, self.branch, self.SELF_SHA, "dirty")
        self.route_self_pull(self.NEW_PR, self.branch, self.NEW_SHA, "clean")
        self.out: list[str] = []

    # ------------------------------------------------------------- helpers
    def git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", *args],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
        )

    def git_show(self, ref: str, path: str) -> str:
        return subprocess.run(
            ["git", "--git-dir", str(self.origin), "show", f"{ref}:{path}"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    def write_policy(self, blocks: list[str], ids: set[str]) -> None:
        (self.root / "manual-dev-channels.yml").write_text(
            manifest_text(*blocks), encoding="utf-8"
        )
        (self.root / "tests" / "test_manual_dev_merge.py").write_text(
            guard_fixture(ids, ids), encoding="utf-8"
        )

    def create_auto_branch(self) -> None:
        self.git("checkout", "-q", "-b", self.branch, "main")
        self.write_policy(
            [self.shell1, self.shell9, self.self77],
            {
                "fah-shell-1",
                f"fah-shell-{self.SOURCE_PR}",
                f"fah-manage-settings-{self.PR}",
            },
        )
        self.git("add", ".")
        self.git("commit", "-q", "-m", "auto channel")
        self.git("push", "-q", "-u", "origin", self.branch)
        self.git("checkout", "-q", "main")

    def advance_main(
        self, blocks: list[str], ids: set[str], message: str = "main moves"
    ) -> None:
        self.write_policy(blocks, ids)
        self.git("add", ".")
        self.git("commit", "-q", "-m", message)
        self.git("push", "-q", "origin", "main")

    def route_source_pull(
        self,
        *,
        head_ref: str = "feat/new",
        head_sha: str = SOURCE_SHA,
        state: str = "open",
        mergeable: object = True,
        mergeable_state: str = "clean",
    ) -> None:
        repo = self.SOURCE_REPO
        files = ("src/a.py", "src/b.py")
        self.reader = getattr(self, "reader", FakeReadGH())
        self.reader.route(
            f"/repos/{repo}/pulls/{self.SOURCE_PR}/files",
            [{"filename": name, "status": "modified"} for name in files],
        )
        self.reader.route(
            f"/repos/{repo}/pulls/{self.SOURCE_PR}",
            {
                "number": self.SOURCE_PR,
                "state": state,
                "draft": False,
                "merged": False,
                "merged_at": None,
                "mergeable": mergeable,
                "mergeable_state": mergeable_state,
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
                "unit": [native_run("unit", head_sha)],
                "parity": [native_run("parity", head_sha)],
            }
            if name:
                return {"check_runs": runs.get(name, [])}
            return {"check_runs": [run for group in runs.values() for run in group]}

        self.reader.route(f"/repos/{repo}/commits/{head_sha}/check-runs", checks)

    def route_self_pull(
        self, number: int, head_ref: str, head_sha: str, mergeable_state: str = "clean"
    ) -> None:
        repo = cg.SELF_REPO
        files = [
            {"filename": "manual-dev-channels.yml", "status": "modified"},
            {"filename": "tests/test_manual_dev_merge.py", "status": "modified"},
        ]
        self.reader.route(f"/repos/{repo}/pulls/{number}/files", files)
        self.reader.route(
            f"/repos/{repo}/pulls/{number}",
            {
                "number": number,
                "state": "open",
                "draft": False,
                "merged": False,
                "merged_at": None,
                "mergeable": mergeable_state != "dirty",
                "mergeable_state": mergeable_state,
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
                "title": "policy",
                "body": "policy",
                "changed_files": 2,
            },
        )
        self.reader.route(
            f"/repos/{repo}/commits/{head_sha}/check-runs",
            {"check_runs": [native_run("test", head_sha)]},
        )

    def auto_pr(
        self,
        *,
        number: int | None = None,
        branch: str | None = None,
        mergeable: str = "CONFLICTING",
        status: str = "DIRTY",
        author: str | None = None,
        title: str | None = None,
    ) -> dict:
        number = self.PR if number is None else number
        return {
            "number": number,
            "title": title
            or f"[auto-channel] fah-shell-{self.SOURCE_PR}: policy для "
            f"{self.SOURCE_REPO}#{self.SOURCE_PR}",
            "headRefName": branch or self.branch,
            "headRepositoryOwner": {"login": "free-autonomy-harness"},
            "isCrossRepository": False,
            "author": {"login": author or ac.GIT_IDENTITY_NAME},
            "mergeable": mergeable,
            "mergeStateStatus": status,
            "baseRefName": "main",
            "headRefOid": self.SELF_SHA,
            "body": "policy body",
        }

    def run_lifecycle(
        self, runner: SplitRunner, pause: str | None = "false", **kwargs
    ) -> list[str]:
        return ac.run_lifecycle(
            runner=runner,
            root=self.root,
            read_client=self.reader,
            pause_value=pause,
            out=self.out.append,
            **kwargs,
        )

    # --------------------------------------------------------------- tests
    def test_pause_decision_values(self) -> None:
        self.assertEqual(ac.pause_decision("false").state, "run")
        self.assertEqual(ac.pause_decision("FALSE").state, "run")
        self.assertEqual(ac.pause_decision("true").state, "paused")
        self.assertEqual(ac.pause_decision(None).state, "unknown")
        self.assertEqual(ac.pause_decision("").state, "unknown")
        self.assertEqual(ac.pause_decision("yes").state, "unknown")

    def test_pause_true_is_noop_and_unknown_fails(self) -> None:
        runner = SplitRunner()
        self.assertEqual(self.run_lifecycle(runner, pause="true"), [])
        self.assertEqual(runner.calls, [])
        with self.assertRaises(ac.AutoChannelError):
            self.run_lifecycle(SplitRunner(), pause=None)

    def test_clean_pr_is_not_touched(self) -> None:
        runner = SplitRunner(
            open_prs=[self.auto_pr(mergeable="MERGEABLE", status="CLEAN")]
        )
        reports = self.run_lifecycle(runner)
        self.assertTrue(any("fresh/clean" in report for report in reports), reports)
        self.assertEqual(runner.count("git", "merge"), 0)
        self.assertEqual(runner.count("git", "push"), 0)
        self.assertEqual(runner.comments, [])
        self.assertEqual(runner.closed, [])

    def test_unknown_mergeability_is_skipped(self) -> None:
        runner = SplitRunner(
            open_prs=[self.auto_pr(mergeable="UNKNOWN", status="UNKNOWN")]
        )
        reports = self.run_lifecycle(runner)
        self.assertTrue(any("mergeability unknown" in r for r in reports), reports)
        self.assertEqual(runner.count("git", "merge"), 0)

    def test_foreign_pr_is_ignored(self) -> None:
        runner = SplitRunner(open_prs=[self.auto_pr(author="someone-else")])
        reports = self.run_lifecycle(runner)
        self.assertEqual(reports, [])
        self.assertEqual(runner.closed, [])
        self.assertEqual(runner.count("git", "merge"), 0)

    def test_dirty_pr_merges_main_and_is_idempotent(self) -> None:
        # Правка main в СЕРЕДИНЕ первого блока: не соседствует с добавлением
        # новых блоков в конец, поэтому merge проходит без конфликта.
        moved = channel_block(
            "fah-shell-1",
            repo=self.SOURCE_REPO,
            pr=1,
            head_ref="feat/renamed",
        )
        self.advance_main([moved], {"fah-shell-1"}, "main moves")
        runner = SplitRunner(open_prs=[self.auto_pr()])
        reports = self.run_lifecycle(runner)
        self.assertTrue(any("updated" in report for report in reports), reports)
        self.assertEqual(runner.count("git", "merge"), 1)
        self.assertEqual(runner.count("git", "push"), 1)
        manifest = self.git_show(self.branch, "manual-dev-channels.yml")
        self.assertIn("feat/renamed", manifest)  # main влит в ветку
        self.assertTrue(runner.edited, "тело PR обновлено lifecycle-секцией")
        body = runner.edited[-1][1]
        self.assertIn("Lifecycle этого policy-PR", body)
        self.assertIn("policy_ref=", body)
        # Повторный прогон: ветка уже содержит main -> noop без push/дублей.
        reports2 = self.run_lifecycle(runner)
        self.assertTrue(any("noop" in report for report in reports2), reports2)
        self.assertEqual(runner.count("git", "push"), 1)

    def test_conflicting_pr_is_rebuilt_on_main(self) -> None:
        self.advance_main(
            [
                self.shell1,
                channel_block(
                    "fah-shell-2",
                    repo=self.SOURCE_REPO,
                    pr=2,
                    head_ref="feat/two",
                ),
            ],
            {"fah-shell-1", "fah-shell-2"},
            "conflicting main",
        )
        runner = SplitRunner(open_prs=[self.auto_pr()])
        reports = self.run_lifecycle(runner)
        self.assertTrue(any("rebuilt" in report for report in reports), reports)
        self.assertEqual(runner.closed, [])
        self.assertEqual(runner.count("gh", "pr", "create"), 0)
        self.assertTrue(
            any(
                "--force-with-lease=" in arg
                for call in runner.calls
                if call[0] == "git"
                for arg in call
            ),
            "force-push обязан нести явный lease",
        )
        manifest = self.git_show(self.branch, "manual-dev-channels.yml")
        self.assertIn("fah-shell-2", manifest)  # свежий main
        self.assertIn(f"fah-shell-{self.SOURCE_PR}", manifest)  # канал сохранён
        self.assertIn(f"fah-manage-settings-{self.PR}", manifest)  # тот же PR
        self.assertTrue(runner.edited)
        self.assertIn("Lifecycle этого policy-PR", runner.edited[-1][1])
        # Повторный прогон не делает второй force-push: ветка уже на main.
        lease_pushes = [
            call
            for call in runner.calls
            if call[0] == "git" and any("--force-with-lease=" in a for a in call)
        ]
        self.run_lifecycle(runner)
        self.assertEqual(
            len(
                [
                    call
                    for call in runner.calls
                    if call[0] == "git" and any("--force-with-lease=" in a for a in call)
                ]
            ),
            len(lease_pushes),
        )

    def test_conflicting_pr_transient_mergeable_unknown_is_skipped_not_closed(
        self,
    ) -> None:
        # Live-кейс #374: rebuild на свежем main упирается в транзиентное
        # mergeable=None/unknown source-PR. Закрывать живой auto-PR из-за
        # этого нельзя: skip до следующего цикла, PR не тронут.
        self.advance_main(
            [
                self.shell1,
                channel_block(
                    "fah-shell-2",
                    repo=self.SOURCE_REPO,
                    pr=2,
                    head_ref="feat/two",
                ),
            ],
            {"fah-shell-1", "fah-shell-2"},
            "conflicting main",
        )
        self.route_source_pull(mergeable=None, mergeable_state="unknown")
        runner = SplitRunner(open_prs=[self.auto_pr()])
        reports = self.run_lifecycle(runner)
        self.assertTrue(any("skip" in report for report in reports), reports)
        self.assertTrue(
            any("transient" in report or "unknown" in report for report in reports),
            reports,
        )
        self.assertEqual(runner.closed, [])

    def test_stale_source_head_is_recreated(self) -> None:
        new_sha = "b" * 40
        new_branch = f"auto/channel/fah-shell-{self.SOURCE_PR}-{new_sha[:12]}"
        self.route_source_pull(head_sha=new_sha)
        self.route_self_pull(self.NEW_PR, new_branch, self.NEW_SHA, "clean")
        runner = SplitRunner(open_prs=[self.auto_pr()])
        reports = self.run_lifecycle(runner)
        self.assertTrue(any("набор устарел" in report for report in reports), reports)
        self.assertEqual(runner.closed, [self.PR])
        self.assertEqual(runner.count("gh", "pr", "create"), 1)

    def test_channel_already_in_main_is_closed(self) -> None:
        self.advance_main(
            [self.shell1, self.shell9],
            {"fah-shell-1", f"fah-shell-{self.SOURCE_PR}"},
            "channel landed",
        )
        runner = SplitRunner(open_prs=[self.auto_pr()])
        reports = self.run_lifecycle(runner)
        self.assertTrue(any("уже в main" in report for report in reports), reports)
        self.assertEqual(runner.closed, [self.PR])
        self.assertEqual(runner.count("git", "merge"), 0)

    def test_app_author_without_bot_suffix_is_ours(self) -> None:
        # Live (2026-12-23): gh pr list --json author идёт через GraphQL и
        # отдаёт App-login БЕЗ суффикса [bot] ("free-autonomy-harness-settings"),
        # тогда как REST -- с суффиксом. Обе формы -- наши auto-PR, иначе
        # lifecycle молча не видит ни одного PR.
        self.advance_main(
            [self.shell1, self.shell9],
            {"fah-shell-1", f"fah-shell-{self.SOURCE_PR}"},
            "channel landed",
        )
        bare = ac.GIT_IDENTITY_NAME.removesuffix("[bot]")
        runner = SplitRunner(open_prs=[self.auto_pr(author=bare)])
        reports = self.run_lifecycle(runner)
        self.assertTrue(any("уже в main" in report for report in reports), reports)
        self.assertEqual(runner.closed, [self.PR])

    def test_app_author_with_app_prefix_is_ours(self) -> None:
        # Live (2026-12-24): свежий gh отдаёт App-автора с префиксом "app/"
        # ("app/free-autonomy-harness-settings") -- lifecycle обязан узнавать
        # и эту форму, иначе молча не видит ни одного своего PR.
        self.advance_main(
            [self.shell1, self.shell9],
            {"fah-shell-1", f"fah-shell-{self.SOURCE_PR}"},
            "channel landed",
        )
        prefixed = "app/" + ac.GIT_IDENTITY_NAME.removesuffix("[bot]")
        runner = SplitRunner(open_prs=[self.auto_pr(author=prefixed)])
        reports = self.run_lifecycle(runner)
        self.assertTrue(any("уже в main" in report for report in reports), reports)
        self.assertEqual(runner.closed, [self.PR])

    def test_duplicates_close_older_and_keep_best(self) -> None:
        runner = SplitRunner(
            open_prs=[
                self.auto_pr(
                    number=self.PR, mergeable="MERGEABLE", status="CLEAN"
                ),
                self.auto_pr(
                    number=76,
                    branch="auto/channel/fah-shell-9-deadbeef0000",
                ),
            ]
        )
        self.run_lifecycle(runner)
        self.assertEqual(runner.closed, [76])
        self.assertEqual(runner.count("git", "merge"), 0)

    def test_dry_run_reports_without_writes(self) -> None:
        runner = SplitRunner(open_prs=[self.auto_pr()])
        reports = self.run_lifecycle(runner, dry_run=True)
        self.assertTrue(any("would refresh" in report for report in reports), reports)
        self.assertEqual(runner.count("git", "merge"), 0)
        self.assertEqual(runner.count("git", "push"), 0)
        self.assertEqual(runner.closed, [])

    def test_max_updates_budget_is_respected(self) -> None:
        runner = SplitRunner(open_prs=[self.auto_pr()])
        reports = self.run_lifecycle(runner, max_updates=0)
        self.assertTrue(any("бюджет" in report for report in reports), reports)
        self.assertEqual(runner.count("git", "merge"), 0)

    def test_main_pause_true_does_not_run(self) -> None:
        runner = SplitRunner()
        code = ac.main(
            ["lifecycle", "--pause-value", "true"],
            runner=runner,
            read_client=self.reader,
            root=self.root,
            out=self.out.append,
        )
        self.assertEqual(code, 0)
        self.assertEqual(runner.calls, [])

    def test_lifecycle_section_replaces_not_grows(self) -> None:
        body = ac.with_lifecycle_section("base body", "первый прогон")
        self.assertIn("первый прогон", body)
        again = ac.with_lifecycle_section(body, "второй прогон")
        self.assertNotIn("первый прогон", again)
        self.assertIn("второй прогон", again)
        self.assertEqual(again.count(ac.LIFECYCLE_MARKER), 1)
        self.assertTrue(again.startswith("base body"))

    def test_lifecycle_changed_only_on_real_pr_mutations(self) -> None:
        # Heartbeat: skip/noop/ERROR/dry-run "would ..." -- не изменение,
        # иначе train<->auto-channel зациклились бы на пустых циклах.
        self.assertFalse(ac.lifecycle_changed([]))
        self.assertFalse(
            ac.lifecycle_changed(
                [
                    "#77: skip -- fresh/clean (MERGEABLE/CLEAN)",
                    "#77: skip -- mergeability unknown",
                    "#77: noop -- ветка уже содержит main",
                    "#77: ERROR boom",
                    "#77: would refresh (CONFLICTING/DIRTY)",
                    "#77: would close -- канал в main",
                ]
            )
        )
        for report in (
            "#77: updated (merge main -> abcdef123456)",
            "#77: rebuilt on main (конфликт)",
            "#77: recreated (X) -> opened #78",
            "#77: closed (канал уже в main)",
        ):
            with self.subTest(report=report):
                self.assertTrue(ac.lifecycle_changed([report]))

    def test_apply_outcome_changed_only_when_pr_opened(self) -> None:
        self.assertTrue(ac.apply_outcome_changed("opened #12: x + self"))
        self.assertFalse(ac.apply_outcome_changed("skipped: live head"))
        self.assertFalse(ac.apply_outcome_changed("skipped: no-op"))
        self.assertFalse(ac.apply_outcome_changed(""))


class _HeartbeatRunner:
    """Runner-двойник: фиксирует gh workflow run и отдаёт заданный rc."""

    def __init__(self, rc: int = 0, stderr: str = "") -> None:
        self.calls: list[list[str]] = []
        self.rc = rc
        self.stderr = stderr

    def run(self, argv, *, cwd=None, check=False):
        argv = [str(arg) for arg in argv]
        self.calls.append(argv)
        if check and self.rc != 0:
            raise ac.AutoChannelError("boom")
        return ac.CommandResult(self.rc, "", self.stderr)


class HeartbeatTest(unittest.TestCase):
    """Heartbeat train без петли: dispatch только после изменений."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.out: list[str] = []

    def test_changed_false_does_not_call_gh(self) -> None:
        runner = _HeartbeatRunner()
        self.assertFalse(
            ac.dispatch_train(
                runner=runner, root=self.root, changed=False, out=self.out.append
            )
        )
        self.assertEqual(runner.calls, [])

    def test_changed_true_dispatches_train_on_main_dry_run_false(self) -> None:
        runner = _HeartbeatRunner()
        self.assertTrue(
            ac.dispatch_train(
                runner=runner, root=self.root, changed=True, out=self.out.append
            )
        )
        self.assertEqual(len(runner.calls), 1)
        argv = runner.calls[0]
        self.assertEqual(argv[:3], ["gh", "workflow", "run"])
        self.assertEqual(argv[3], "merge-train.yml")
        self.assertEqual(argv[argv.index("--repo") + 1], ac.SELF_REPO)
        self.assertEqual(argv[argv.index("--ref") + 1], "main")
        self.assertEqual(argv[argv.index("-f") + 1], "dry_run=false")
        # Поля и данные в argv не интерполируются.
        self.assertNotIn("${{", " ".join(argv))

    def test_dispatch_failure_is_warning_not_crash(self) -> None:
        runner = _HeartbeatRunner(rc=1, stderr="HTTP 403")
        self.assertFalse(
            ac.dispatch_train(
                runner=runner, root=self.root, changed=True, out=self.out.append
            )
        )
        self.assertTrue(any("WARNING" in line for line in self.out), self.out)

    def test_main_lifecycle_dispatches_only_when_changed(self) -> None:
        runner = _HeartbeatRunner()
        with mock.patch.object(ac, "_ensure_git_identity"), mock.patch.object(ac, "GitHub"), mock.patch.object(
            ac, "run_lifecycle", return_value=["#77: skip -- fresh/clean"]
        ):
            code = ac.main(
                ["lifecycle", "--pause-value", "false"],
                runner=runner,
                read_client=FakeReadGH(),
                root=self.root,
                out=self.out.append,
            )
        self.assertEqual(code, 0)
        self.assertEqual(runner.calls, [])

        runner = _HeartbeatRunner()
        with mock.patch.object(ac, "_ensure_git_identity"), mock.patch.object(ac, "GitHub"), mock.patch.object(
            ac,
            "run_lifecycle",
            return_value=["#77: rebuilt on main (конфликт)"],
        ):
            code = ac.main(
                ["lifecycle", "--pause-value", "false"],
                runner=runner,
                read_client=FakeReadGH(),
                root=self.root,
                out=self.out.append,
            )
        self.assertEqual(code, 0)
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(runner.calls[0][:4], ["gh", "workflow", "run", "merge-train.yml"])

    def test_main_lifecycle_dry_run_and_paused_never_dispatch(self) -> None:
        for argv, pause in (
            (["lifecycle", "--pause-value", "false", "--dry-run"], "false"),
            (["lifecycle", "--pause-value", "true"], "true"),
            (["lifecycle", "--pause-value", "true"], "false"),
        ):
            with self.subTest(argv=argv):
                runner = _HeartbeatRunner()
                with mock.patch.object(ac, "_ensure_git_identity"), mock.patch.object(ac, "GitHub"), mock.patch.object(
                    ac,
                    "run_lifecycle",
                    return_value=["#77: would refresh (CONFLICTING/DIRTY)"],
                ):
                    code = ac.main(
                        argv,
                        runner=runner,
                        read_client=FakeReadGH(),
                        root=self.root,
                        out=self.out.append,
                    )
                self.assertEqual(code, 0)
                self.assertEqual(runner.calls, [])

    def test_main_lifecycle_unknown_pause_fails_closed_without_dispatch(self) -> None:
        runner = _HeartbeatRunner()
        with mock.patch.object(ac, "_ensure_git_identity"), mock.patch.object(ac, "GitHub"), mock.patch.object(ac, "run_lifecycle") as lifecycle:
            code = ac.main(
                ["lifecycle", "--pause-value", ""],
                runner=runner,
                read_client=FakeReadGH(),
                root=self.root,
                out=self.out.append,
            )
        self.assertEqual(code, 2)
        lifecycle.assert_not_called()
        self.assertEqual(runner.calls, [])

    def test_main_apply_all_dispatches_once_for_opened_only(self) -> None:
        plan_path = self.root / "plan.json"
        plan_path.write_text(
            json.dumps(plan_with(proposal_dict())), encoding="utf-8"
        )
        runner = _HeartbeatRunner()
        with mock.patch.object(ac, "_ensure_git_identity"), mock.patch.object(ac, "GitHub"), mock.patch.object(
            ac, "apply_proposal", return_value="skipped: live head"
        ):
            code = ac.main(
                ["apply-all", "--plan", str(plan_path), "--pause-value", "false"],
                runner=runner,
                read_client=FakeReadGH(),
                root=self.root,
                out=self.out.append,
            )
        self.assertEqual(code, 0)
        self.assertEqual(runner.calls, [])

        runner = _HeartbeatRunner()
        with mock.patch.object(ac, "_ensure_git_identity"), mock.patch.object(ac, "GitHub"), mock.patch.object(
            ac,
            "apply_proposal",
            side_effect=["opened #12: fah-shell-5", "skipped: branch exists"],
        ):
            code = ac.main(
                ["apply-all", "--plan", str(plan_path), "--pause-value", "false"],
                runner=runner,
                read_client=FakeReadGH(),
                root=self.root,
                out=self.out.append,
            )
        self.assertEqual(code, 0)
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(runner.calls[0][:4], ["gh", "workflow", "run", "merge-train.yml"])

    def test_main_apply_failure_does_not_dispatch(self) -> None:
        plan_path = self.root / "plan.json"
        plan_path.write_text(
            json.dumps(plan_with(proposal_dict())), encoding="utf-8"
        )
        runner = _HeartbeatRunner()
        with mock.patch.object(ac, "_ensure_git_identity"), mock.patch.object(ac, "GitHub"), mock.patch.object(
            ac, "apply_proposal", side_effect=ac.AutoChannelError("boom")
        ):
            code = ac.main(
                ["apply-all", "--plan", str(plan_path), "--pause-value", "false"],
                runner=runner,
                read_client=FakeReadGH(),
                root=self.root,
                out=self.out.append,
            )
        self.assertEqual(code, 1)
        self.assertEqual(runner.calls, [])


if __name__ == "__main__":
    unittest.main()
