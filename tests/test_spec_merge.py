"""Тесты доверенного merge SPEC PR (manage-settings/scripts/spec_merge.py).

Главный инвариант: admin-путь (обход branch protection) работает ТОЛЬКО для
data-файла из декларативного allowlist (fah.config.yml, секция spec_merge).
PR с кодом/конфигом merge-ться не должен. Дополнительно (P2 admin-bypass):
список файлов читается всеми страницами с верхней границей, merge пришпилен
к точному head SHA, input allowed_files может только сужать конфиг, а
workflow закрыт actor-гейтом.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
WF_DIR = ROOT / ".github" / "workflows"
sys.path.insert(0, str(SCRIPTS))

import spec_merge  # noqa: E402

HEAD_SHA = "a" * 40
OTHER_SHA = "b" * 40


class FakeGH:
    """Подмена GitHub-клиента: PR, файлы (с пагинацией), ответ merge."""

    def __init__(
        self,
        *,
        state: str = "open",
        merged: bool = False,
        files: list[str] | None = None,
        merge_response: dict | None = None,
        head_sha: str = HEAD_SHA,
        head_sequence: list[str] | None = None,
    ) -> None:
        self.state = state
        self.merged = merged
        self.files = files if files is not None else ["SPEC.md"]
        self.head_sha = head_sha
        self.head_sequence = list(head_sequence) if head_sequence else None
        self.merge_response = merge_response if merge_response is not None else {"merged": True, "sha": "deadbeef"}
        self.merge_calls: list[tuple[str, int, dict]] = []
        self.get_calls: list[str] = []

    def _files_page(self, path: str) -> list[dict]:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
        page = int(query.get("page", ["1"])[0])
        per_page = int(query.get("per_page", ["100"])[0])
        start = (page - 1) * per_page
        return [{"filename": name} for name in self.files[start : start + per_page]]

    def _head(self) -> str:
        if not self.head_sequence:
            return self.head_sha
        if len(self.head_sequence) > 1:
            return self.head_sequence.pop(0)
        return self.head_sequence[0]

    def get(self, path: str) -> object:
        self.get_calls.append(path)
        if "/files" in path:
            return self._files_page(path)
        if "/pulls/" in path:
            return {
                "number": 12,
                "state": self.state,
                "merged": self.merged,
                "head": {"sha": self._head()},
            }
        raise AssertionError(f"unexpected GET {path}")

    def put(self, path: str, data: dict | None = None) -> object:
        self.merge_calls.append((path, len(self.merge_calls), data or {}))
        return self.merge_response


class GuardTest(unittest.TestCase):
    def test_allowed_file_passes(self) -> None:
        spec_merge.check_files(["SPEC.md"], ("SPEC.md",))

    def test_code_file_is_rejected(self) -> None:
        with self.assertRaises(spec_merge.SpecMergeError) as ctx:
            spec_merge.check_files(["SPEC.md", "src/app.ts"], ("SPEC.md",))
        self.assertIn("src/app.ts", str(ctx.exception))

    def test_workflow_file_is_rejected(self) -> None:
        with self.assertRaises(spec_merge.SpecMergeError):
            spec_merge.check_files([".github/workflows/evil.yml"], ("SPEC.md",))

    def test_empty_pr_is_rejected(self) -> None:
        with self.assertRaises(spec_merge.SpecMergeError):
            spec_merge.check_files([], ("SPEC.md",))

    def test_empty_allowlist_is_rejected(self) -> None:
        with self.assertRaises(spec_merge.SpecMergeError):
            spec_merge.check_files(["SPEC.md"], ())


class ChangedFilesTest(unittest.TestCase):
    def test_files_from_api(self) -> None:
        gh = FakeGH(files=["SPEC.md", "README.md"])
        self.assertEqual(
            spec_merge.changed_files(gh, "o/r", 12), ["SPEC.md", "README.md"]
        )

    def test_pagination_reads_all_pages(self) -> None:
        files = ["SPEC.md"] + [f"docs/f{i}.md" for i in range(104)]
        gh = FakeGH(files=files)
        self.assertEqual(spec_merge.changed_files(gh, "o/r", 12), files)
        self.assertTrue(any("page=2" in path for path in gh.get_calls))

    def test_more_than_max_files_is_rejected(self) -> None:
        files = ["SPEC.md"] + [f"docs/f{i}.md" for i in range(150)]
        gh = FakeGH(files=files)
        with self.assertRaises(spec_merge.SpecMergeError) as ctx:
            spec_merge.changed_files(gh, "o/r", 12, max_files=150)
        self.assertIn("max_files", str(ctx.exception))

    def test_exactly_max_files_is_allowed(self) -> None:
        files = [f"docs/f{i}.md" for i in range(100)]
        gh = FakeGH(files=files)
        self.assertEqual(
            spec_merge.changed_files(gh, "o/r", 12, max_files=100), files
        )


class ConfigTest(unittest.TestCase):
    def _write_config(self, directory: str, text: str) -> Path:
        path = Path(directory) / "fah.config.yml"
        path.write_text(text, encoding="utf-8")
        return path

    def test_canonical_config_declares_spec_merge(self) -> None:
        cfg = spec_merge.load_config({}, config_path=ROOT / "fah.config.yml")
        doc = yaml.safe_load((ROOT / "fah.config.yml").read_text(encoding="utf-8"))
        section = doc["spec_merge"]
        self.assertEqual(list(cfg.allowed_files), list(section["allowed_files"]))
        self.assertEqual(cfg.max_files, section["max_files"])
        self.assertTrue(cfg.allowed_files)
        self.assertGreater(cfg.max_files, 0)

    def test_config_values_parsed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_config(
                tmp,
                "spec_merge:\n  allowed_files:\n    - A.md\n    - B.md\n  max_files: 42\n",
            )
            cfg = spec_merge.load_config({}, config_path=path)
        self.assertEqual(cfg.allowed_files, ("A.md", "B.md"))
        self.assertEqual(cfg.max_files, 42)

    def test_env_overrides_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_config(
                tmp,
                "spec_merge:\n  allowed_files: [A.md]\n  max_files: 42\n",
            )
            cfg = spec_merge.load_config(
                {
                    spec_merge.ENV_ALLOWED_FILES: "X.md, Y.md",
                    spec_merge.ENV_MAX_FILES: "7",
                },
                config_path=path,
            )
        self.assertEqual(cfg.allowed_files, ("X.md", "Y.md"))
        self.assertEqual(cfg.max_files, 7)

    def test_empty_env_keeps_config_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_config(
                tmp,
                "spec_merge:\n  allowed_files: [A.md]\n  max_files: 42\n",
            )
            cfg = spec_merge.load_config(
                {spec_merge.ENV_ALLOWED_FILES: "", spec_merge.ENV_MAX_FILES: ""},
                config_path=path,
            )
        self.assertEqual(cfg.allowed_files, ("A.md",))
        self.assertEqual(cfg.max_files, 42)

    def test_missing_section_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_config(tmp, "version: 1\n")
            with self.assertRaises(spec_merge.SpecMergeError):
                spec_merge.load_config({}, config_path=path)

    def test_missing_file_fails_closed(self) -> None:
        with self.assertRaises(spec_merge.SpecMergeError):
            spec_merge.load_config({}, config_path="/nonexistent/fah.config.yml")

    def test_invalid_values_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_config(
                tmp,
                "spec_merge:\n  allowed_files: A.md\n  max_files: 0\n",
            )
            with self.assertRaises(spec_merge.SpecMergeError):
                spec_merge.load_config({}, config_path=path)
        for env in (
            {spec_merge.ENV_ALLOWED_FILES: "A.md", spec_merge.ENV_MAX_FILES: "0"},
            {spec_merge.ENV_ALLOWED_FILES: "A.md", spec_merge.ENV_MAX_FILES: "abc"},
        ):
            with self.subTest(env=env):
                with tempfile.TemporaryDirectory() as tmp:
                    path = self._write_config(
                        tmp, "spec_merge:\n  allowed_files: [A.md]\n  max_files: 10\n"
                    )
                    with self.assertRaises(spec_merge.SpecMergeError):
                        spec_merge.load_config(env, config_path=path)

    def test_broken_yaml_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_config(tmp, "spec_merge: [unclosed\n")
            with self.assertRaises(spec_merge.SpecMergeError):
                spec_merge.load_config({}, config_path=path)


class AllowedNarrowingTest(unittest.TestCase):
    def test_no_request_keeps_configured_allowlist(self) -> None:
        self.assertEqual(
            spec_merge.resolve_allowed(("A.md", "B.md")), ("A.md", "B.md")
        )

    def test_request_may_narrow(self) -> None:
        self.assertEqual(
            spec_merge.resolve_allowed(("A.md", "B.md"), "B.md"), ("B.md",)
        )

    def test_request_widening_is_rejected(self) -> None:
        with self.assertRaises(spec_merge.SpecMergeError) as ctx:
            spec_merge.resolve_allowed(("A.md",), "A.md,scripts/x.py")
        self.assertIn("scripts/x.py", str(ctx.exception))

    def test_request_outside_allowlist_is_rejected(self) -> None:
        with self.assertRaises(spec_merge.SpecMergeError):
            spec_merge.resolve_allowed(("A.md",), "scripts/x.py")

    def test_explicit_empty_request_is_rejected(self) -> None:
        with self.assertRaises(spec_merge.SpecMergeError):
            spec_merge.resolve_allowed(("A.md",), "")

    def test_empty_configured_allowlist_is_rejected(self) -> None:
        with self.assertRaises(spec_merge.SpecMergeError):
            spec_merge.resolve_allowed((), "A.md")


class NoHardcodeTest(unittest.TestCase):
    def test_script_has_no_hardcoded_file_names(self) -> None:
        text = (SCRIPTS / "spec_merge.py").read_text(encoding="utf-8")
        # Allowlist имён файлов — только из fah.config.yml/env.
        self.assertNotIn("SPEC.md", text)
        self.assertNotIn("DEFAULT_ALLOWED_FILES", text)


class MainTest(unittest.TestCase):
    def _run(self, gh: FakeGH, argv: list[str], env_extra: dict | None = None) -> tuple[int, dict]:
        out_file = ""
        env = {
            "GH_TOKEN": "t",
            spec_merge.ENV_ALLOWED_FILES: "",
            spec_merge.ENV_MAX_FILES: "",
        }
        env.update(env_extra or {})
        with tempfile.TemporaryDirectory() as tmp:
            out_file = str(Path(tmp) / "result.json")
            argv = argv + ["--out", out_file]
            with mock.patch.dict(os.environ, env), mock.patch.object(
                spec_merge, "GitHub", lambda token=None: gh
            ), redirect_stdout(io.StringIO()):
                rc = spec_merge.main(argv)
            data = json.loads(Path(out_file).read_text(encoding="utf-8"))
        return rc, data

    def _argv(self, *extra: str) -> list[str]:
        return ["--repo", "o/r", "--pr", "12", "--head-sha", HEAD_SHA, *extra]

    def test_merges_spec_only_pr(self) -> None:
        gh = FakeGH()
        rc, data = self._run(gh, self._argv())
        self.assertEqual(rc, 0)
        self.assertTrue(data["merged"])
        self.assertEqual(data["files"], ["SPEC.md"])
        self.assertEqual(len(gh.merge_calls), 1)

    def test_merge_payload_is_pinned_to_exact_head_sha(self) -> None:
        gh = FakeGH()
        rc, _ = self._run(gh, self._argv())
        self.assertEqual(rc, 0)
        self.assertEqual(gh.merge_calls[0][2].get("sha"), HEAD_SHA)

    def test_refuses_pr_with_code(self) -> None:
        gh = FakeGH(files=["SPEC.md", "src/app.ts"])
        rc, data = self._run(gh, self._argv())
        self.assertEqual(rc, 1)
        self.assertFalse(data["merged"])
        self.assertIn("src/app.ts", data["reason"])
        self.assertEqual(gh.merge_calls, [])

    def test_refuses_code_file_beyond_first_page(self) -> None:
        # >100 файлов: первые 100 — разрешённые, 101-й — код. Старый guard
        # читал только первую страницу и пропускал код.
        allowed = ["SPEC.md"] + [f"docs/f{i}.md" for i in range(99)]
        files = allowed + ["scripts/evil.py"]
        gh = FakeGH(files=files)
        rc, data = self._run(
            gh,
            self._argv(),
            env_extra={spec_merge.ENV_ALLOWED_FILES: ",".join(allowed)},
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data["merged"])
        self.assertIn("scripts/evil.py", data["reason"])
        self.assertEqual(gh.merge_calls, [])

    def test_refuses_pr_with_more_than_max_files(self) -> None:
        files = ["SPEC.md"] + [f"docs/f{i}.md" for i in range(150)]
        gh = FakeGH(files=files)
        rc, data = self._run(
            gh,
            self._argv(),
            env_extra={
                spec_merge.ENV_ALLOWED_FILES: "SPEC.md",
                spec_merge.ENV_MAX_FILES: "150",
            },
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data["merged"])
        self.assertIn("max_files", data["reason"])
        self.assertEqual(gh.merge_calls, [])

    def test_refuses_stale_head_sha(self) -> None:
        gh = FakeGH(head_sha=HEAD_SHA)
        rc, data = self._run(
            gh, ["--repo", "o/r", "--pr", "12", "--head-sha", OTHER_SHA]
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data["merged"])
        self.assertIn("head SHA", data["reason"])
        self.assertEqual(gh.merge_calls, [])

    def test_refuses_head_change_before_merge(self) -> None:
        # TOCTOU: первый GET совпал с пином, перед merge head уже другой.
        gh = FakeGH(head_sequence=[HEAD_SHA, OTHER_SHA])
        rc, data = self._run(gh, self._argv())
        self.assertEqual(rc, 1)
        self.assertFalse(data["merged"])
        self.assertIn("head SHA", data["reason"])
        self.assertEqual(gh.merge_calls, [])

    def test_invalid_head_sha_format_is_rejected(self) -> None:
        for bad in ("", "abc", "A" * 40, "g" * 40, "a" * 41):
            with self.subTest(bad=bad):
                gh = FakeGH()
                rc, data = self._run(
                    gh, ["--repo", "o/r", "--pr", "12", "--head-sha", bad]
                )
                self.assertEqual(rc, 1)
                self.assertFalse(data["merged"])
                self.assertEqual(gh.get_calls, [])
                self.assertEqual(gh.merge_calls, [])

    def test_head_sha_arg_is_required(self) -> None:
        with mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit):
                spec_merge.main(["--repo", "o/r", "--pr", "12"])

    def test_allowed_files_cannot_widen_config(self) -> None:
        gh = FakeGH(files=["SPEC.md", "scripts/x.py"])
        rc, data = self._run(gh, self._argv("--allowed-files", "SPEC.md,scripts/x.py"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["merged"])
        self.assertIn("scripts/x.py", data["reason"])
        self.assertEqual(gh.merge_calls, [])

    def test_allowed_files_may_narrow_config(self) -> None:
        gh = FakeGH()
        rc, _ = self._run(gh, self._argv("--allowed-files", "SPEC.md"))
        self.assertEqual(rc, 0)
        self.assertEqual(len(gh.merge_calls), 1)

    def test_already_merged_pr_is_success(self) -> None:
        gh = FakeGH(state="closed", merged=True)
        rc, data = self._run(gh, self._argv())
        self.assertEqual(rc, 0)
        self.assertTrue(data["merged"])
        self.assertTrue(data["already_merged"])
        self.assertEqual(gh.merge_calls, [])

    def test_merge_refused_by_github_is_reported(self) -> None:
        gh = FakeGH(merge_response={"merged": False, "message": "Base branch was modified"})
        rc, data = self._run(gh, self._argv())
        self.assertEqual(rc, 1)
        self.assertFalse(data["merged"])
        self.assertIn("Base branch was modified", data["reason"])
        # Не конфликт — rebase даже не пытались.
        self.assertFalse(data.get("rebase_attempted"))
        self.assertFalse(any("update-branch" in path for path, _, _ in gh.merge_calls))


class RebaseFakeGH(FakeGH):
    """PR сначала dirty: merge падает 405, update-branch чинит ветку."""

    def __init__(self, *, after_rebase: str, merge_responses: list[dict], author: str = "free-autonomy-harness-bot[bot]") -> None:
        super().__init__(head_sha="b" * 40)
        self.author = author
        self.merge_responses = list(merge_responses)
        self.states = ["dirty", after_rebase]
        self.comments: list[str] = []
        self.closed = False
        self.update_branch_calls = 0

    def get(self, path: str) -> object:
        self.get_calls.append(path)
        if "/files" in path:
            return self._files_page(path)
        if "/pulls/" in path:
            # последнее состояние держится бесконечно
            state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
            return {
                "number": 12,
                "state": "open",
                "merged": False,
                "head": {"sha": self.head_sha},
                "mergeable_state": state,
                "user": {"login": self.author},
            }
        raise AssertionError(f"unexpected GET {path}")

    def put(self, path: str, data: dict | None = None) -> object:
        if "update-branch" in path:
            self.update_branch_calls += 1
            return {"message": "Rebase queued"}
        self.merge_calls.append((path, len(self.merge_calls), data or {}))
        return self.merge_responses.pop(0) if self.merge_responses else {"merged": True, "sha": "cafe"}

    def post(self, path: str, data: dict | None = None) -> object:
        if "/comments" in path:
            self.comments.append(str((data or {}).get("body") or ""))
            return {"id": 1}
        raise AssertionError(f"unexpected POST {path}")

    def patch(self, path: str, data: dict | None = None) -> object:
        if path.endswith("/issues/12") and (data or {}).get("state") == "closed":
            self.closed = True
            return {"state": "closed"}
        raise AssertionError(f"unexpected PATCH {path}")


class RebaseRetryTest(unittest.TestCase):
    def _run(self, gh: RebaseFakeGH) -> tuple[int, dict]:
        clock = [1000.0]

        def fake_sleep(seconds):
            clock[0] += seconds

        with tempfile.TemporaryDirectory() as tmp:
            out_file = str(Path(tmp) / "result.json")
            env = {
                "GH_TOKEN": "t",
                spec_merge.ENV_ALLOWED_FILES: "",
                spec_merge.ENV_MAX_FILES: "",
            }
            with mock.patch.dict(os.environ, env), mock.patch.object(
                spec_merge, "GitHub", lambda token=None: gh
            ), mock.patch("spec_merge.time.sleep", fake_sleep), mock.patch(
                "spec_merge.time.monotonic", lambda: clock[0]
            ), redirect_stdout(io.StringIO()):
                rc = spec_merge.main([
                    "--repo", "o/r", "--pr", "12",
                    "--head-sha", gh.head_sha,
                    "--out", out_file,
                ])
            data = json.loads(Path(out_file).read_text(encoding="utf-8"))
        return rc, data

    def test_conflict_rebase_then_merge(self) -> None:
        """Живой кейс PR sandbox#15: dirty PR, rebase чинит, merge проходит."""
        gh = RebaseFakeGH(
            after_rebase="clean",
            merge_responses=[
                {"merged": False, "message": "Pull Request has merge conflicts"},
                {"merged": True, "sha": "cafe" * 10},
            ],
        )
        rc, data = self._run(gh)
        self.assertEqual(rc, 0)
        self.assertTrue(data["merged"])
        self.assertTrue(data["rebase_attempted"])
        self.assertEqual(gh.update_branch_calls, 1)
        self.assertEqual(len(gh.merge_calls), 2)
        self.assertEqual(gh.comments, [])
        for _, _, payload in gh.merge_calls:
            self.assertEqual(payload.get("sha"), gh.head_sha)

    def test_conflict_rebase_fails_comments_and_closes_bot_pr(self) -> None:
        gh = RebaseFakeGH(
            after_rebase="dirty",
            merge_responses=[
                {"merged": False, "message": "Pull Request has merge conflicts"},
            ],
        )
        rc, data = self._run(gh)
        self.assertEqual(rc, 1)
        self.assertFalse(data["merged"])
        self.assertTrue(data["rebase_attempted"])
        self.assertEqual(gh.update_branch_calls, 1)
        self.assertEqual(len(gh.comments), 1)
        self.assertIn("конфликт", gh.comments[0])
        # автор — бот: PR закрыт как устаревший снимок
        self.assertTrue(data.get("closed"))
        self.assertTrue(gh.closed)

    def test_conflict_human_pr_commented_not_closed(self) -> None:
        gh = RebaseFakeGH(
            after_rebase="dirty",
            merge_responses=[
                {"merged": False, "message": "Pull Request has merge conflicts"},
            ],
            author="some-human",
        )
        rc, data = self._run(gh)
        self.assertEqual(rc, 1)
        self.assertFalse(data.get("closed"))
        self.assertFalse(gh.closed)
        self.assertEqual(len(gh.comments), 1)

    def test_guard_rerun_after_rebase(self) -> None:
        """После rebase файлы перепроверяются: код в PR не пройдёт."""
        gh = RebaseFakeGH(
            after_rebase="clean",
            merge_responses=[
                {"merged": False, "message": "Pull Request has merge conflicts"},
            ],
        )
        original_put = gh.put

        def put(path, data=None):
            if "update-branch" in path:
                gh.files = ["SPEC.md", "src/x.ts"]  # rebase «принёс» код
            return original_put(path, data)

        gh.put = put
        rc, data = self._run(gh)
        self.assertEqual(rc, 1)
        self.assertFalse(data["merged"])
        self.assertIn("src/x.ts", data["reason"])
        self.assertEqual(len(gh.merge_calls), 1)  # второй merge не вызывали


class WorkflowActorGateTest(unittest.TestCase):
    """Actor-гейт и exact-SHA контракт workflow manage / spec-merge."""

    def _doc(self) -> dict:
        doc = yaml.safe_load((WF_DIR / "spec-merge.yml").read_text(encoding="utf-8")) or {}
        self.assertIsInstance(doc, dict)
        return doc

    def _steps(self) -> list[dict]:
        job = (self._doc().get("jobs") or {}).get("merge") or {}
        steps = job.get("steps") or []
        self.assertTrue(steps)
        return steps

    def _step(self, name: str) -> dict:
        for step in self._steps():
            if isinstance(step, dict) and step.get("name") == name:
                return step
        self.fail(f"нет шага {name!r}")

    def test_inputs_require_head_sha_and_empty_allowed_files_default(self) -> None:
        triggers = self._doc().get(True, self._doc().get("on"))
        inputs = (triggers.get("workflow_dispatch") or {}).get("inputs") or {}
        self.assertTrue(inputs["head_sha"]["required"])
        self.assertEqual(inputs["head_sha"]["type"], "string")
        self.assertFalse(inputs["allowed_files"]["required"])
        self.assertEqual(inputs["allowed_files"]["default"], "")

    def test_actor_gate_runs_before_admin_token(self) -> None:
        names = [str(step.get("name") or "") for step in self._steps()]
        self.assertIn("Actor gate", names)
        self.assertIn("Admin App token", names)
        self.assertLess(names.index("Actor gate"), names.index("Admin App token"))

    def test_actor_gate_matches_kernel_merge_semantics(self) -> None:
        gate = self._step("Actor gate")
        env = gate.get("env") or {}
        self.assertEqual(env.get("ACTOR"), "${{ github.actor }}")
        self.assertEqual(env.get("OPERATOR"), "${{ vars.HARNESS_OPERATOR }}")
        self.assertEqual(
            env.get("BOT_ACTOR"),
            "${{ vars.HARNESS_BOT_ACTOR || 'free-autonomy-harness-bot[bot]' }}",
        )

    def _run_gate(self, *, actor: str, operator: str | None) -> subprocess.CompletedProcess[str]:
        gate = self._step("Actor gate")
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in {"ACTOR", "OPERATOR", "BOT_ACTOR"}
        }
        env["ACTOR"] = actor
        env["BOT_ACTOR"] = "free-autonomy-harness-bot[bot]"
        if operator is not None:
            env["OPERATOR"] = operator
        shell = shutil.which("bash") or shutil.which("sh") or "/bin/sh"
        return subprocess.run(
            [shell, "-c", gate["run"]],
            env=env,
            text=True,
            capture_output=True,
        )

    def test_actor_gate_allows_harness_bot(self) -> None:
        proc = self._run_gate(actor="free-autonomy-harness-bot[bot]", operator=None)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_actor_gate_allows_operator(self) -> None:
        proc = self._run_gate(actor="beassaf01", operator="beassaf01")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_actor_gate_rejects_foreign_actor(self) -> None:
        for actor, operator in (
            ("evil[bot]", "beassaf01"),
            ("free-autonomy-harness-settings[bot]", "beassaf01"),
            ("beassaf01", None),
            ("beassaf01", ""),
            ("", ""),
        ):
            with self.subTest(actor=actor, operator=operator):
                proc = self._run_gate(actor=actor, operator=operator)
                self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("не вправе запускать spec-merge", proc.stdout)

    def test_merge_step_pins_head_sha_via_env(self) -> None:
        step = self._step("Merge SPEC PR")
        env = step.get("env") or {}
        self.assertEqual(env.get("MERGE_HEAD_SHA"), "${{ inputs.head_sha }}")
        run = str(step.get("run") or "")
        self.assertIn('--head-sha "$MERGE_HEAD_SHA"', run)
        self.assertNotIn("${{", run)


class BoundedConfigReadTest(unittest.TestCase):
    """fah.config.yml в spec_merge читается с лимитом MAX_CONFIG_FILE_BYTES."""

    BODY = "spec_merge:\n  allowed_files: [A.md]\n  max_files: 5\n"

    def test_oversized_config_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fah.config.yml"
            path.write_text(
                self.BODY + "#" * spec_merge.MAX_CONFIG_FILE_BYTES + "\n",
                encoding="utf-8",
            )
            with self.assertRaises(spec_merge.SpecMergeError) as ctx:
                spec_merge.load_config({}, config_path=path)
        self.assertIn("cannot read", str(ctx.exception))

    def test_at_limit_config_is_identical(self) -> None:
        head = self.BODY + "# "
        pad = spec_merge.MAX_CONFIG_FILE_BYTES - len(head.encode()) - 1
        text = head + "x" * pad + "\n"
        self.assertEqual(len(text.encode()), spec_merge.MAX_CONFIG_FILE_BYTES)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fah.config.yml"
            path.write_text(text, encoding="utf-8")
            cfg = spec_merge.load_config({}, config_path=path)
        self.assertEqual(cfg.allowed_files, ("A.md",))
        self.assertEqual(cfg.max_files, 5)

    def test_symlink_config_followed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real.yml"
            real.write_text(self.BODY, encoding="utf-8")
            link = Path(tmp) / "fah.config.yml"
            link.symlink_to(real)
            cfg = spec_merge.load_config({}, config_path=link)
        self.assertEqual(cfg.allowed_files, ("A.md",))


if __name__ == "__main__":
    unittest.main()
