"""Тесты доверенного merge SPEC PR (manage-settings/scripts/spec_merge.py).

Главный инвариант: admin-путь (обход branch protection) работает ТОЛЬКО для
ровно одного data-файла `SPEC.md` в разрешённом проекте, на проверенном head
SHA. PR с кодом/конфигом, форк, чужой base, недоверенный автор и подмена head
merge-ться не должны.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import spec_merge  # noqa: E402

TARGET = "free-autonomy-harness/fain"
HEAD_A = "a" * 40
HEAD_B = "b" * 40
HEAD_C = "c" * 40
BASE_SHA = "d" * 40
MERGED_SHA = "e" * 40


def make_pr(
    *,
    head_sha: str = HEAD_A,
    base_ref: str = "main",
    base_repo: str = TARGET,
    head_repo: str = TARGET,
    author: str = "free-autonomy-harness-bot[bot]",
    association: str = "NONE",
    changed_files: int = 1,
    state: str = "open",
    merged: bool = False,
    mergeable_state: str = "clean",
) -> dict:
    return {
        "number": 12,
        "state": state,
        "merged": merged,
        "changed_files": changed_files,
        "mergeable_state": mergeable_state,
        "base": {
            "ref": base_ref,
            "sha": BASE_SHA,
            "repo": {"full_name": base_repo},
        },
        "head": {
            "ref": "harness/spec-12",
            "sha": head_sha,
            "repo": {"full_name": head_repo},
        },
        "user": {"login": author},
        "author_association": association,
    }


class FakeGH:
    """Подмена GitHub-клиента: PR (с пагинацией файлов) и ответ merge."""

    def __init__(
        self,
        *,
        state: str = "open",
        merged: bool = False,
        files: list[str] | None = None,
        merge_response: dict | None = None,
        changed_files: int | None = None,
        **pr_kwargs,
    ) -> None:
        self.state = state
        self.merged = merged
        self.files = files if files is not None else ["SPEC.md"]
        self._changed_files = changed_files
        self.merge_responses = (
            [merge_response] if merge_response is not None else [{"merged": True, "sha": MERGED_SHA}]
        )
        self.merge_calls: list[dict] = []
        self.update_branch_calls: list[dict] = []
        self.pr_kwargs = pr_kwargs

    @property
    def changed_files(self) -> int:
        return (
            self._changed_files
            if self._changed_files is not None
            else len(self.files)
        )

    def pr(self, **overrides) -> dict:
        payload = make_pr(
            state=self.state,
            merged=self.merged,
            changed_files=self.changed_files,
            **self.pr_kwargs,
        )
        payload.update(overrides)
        return payload

    def get(self, path: str) -> object:
        if "/files" in path:
            page = 1
            for part in path.split("?", 1)[-1].split("&"):
                if part.startswith("page="):
                    page = int(part.split("=", 1)[1])
            chunk = self.files[(page - 1) * 100 : page * 100]
            return [{"filename": name} for name in chunk]
        if "/pulls/" in path:
            return self.pr()
        raise AssertionError(f"unexpected GET {path}")

    def put(self, path: str, data: dict | None = None) -> object:
        if "update-branch" in path:
            self.update_branch_calls.append(dict(data or {}))
            return {"message": "Rebase queued"}
        self.merge_calls.append(dict(data or {}))
        return self.merge_responses.pop(0) if self.merge_responses else {"merged": True, "sha": MERGED_SHA}


class GuardTest(unittest.TestCase):
    def test_allowed_file_passes(self) -> None:
        self.assertEqual(
            spec_merge.check_files(["SPEC.md"]), "SPEC.md"
        )

    def test_code_file_is_rejected(self) -> None:
        with self.assertRaises(spec_merge.SpecMergeError) as ctx:
            spec_merge.check_files(["SPEC.md", "src/app.ts"])
        self.assertIn("src/app.ts", str(ctx.exception))

    def test_workflow_file_is_rejected(self) -> None:
        with self.assertRaises(spec_merge.SpecMergeError) as ctx:
            spec_merge.check_files([".github/workflows/evil.yml"])
        self.assertIn(".github/", str(ctx.exception))

    def test_scripts_and_publish_paths_are_rejected(self) -> None:
        for path in ("scripts/spec_merge.py", "publish/deploy.py"):
            with self.subTest(path=path):
                with self.assertRaises(spec_merge.SpecMergeError):
                    spec_merge.check_files([path])

    def test_second_file_is_rejected_even_if_data(self) -> None:
        with self.assertRaises(spec_merge.SpecMergeError):
            spec_merge.check_files(["SPEC.md", "docs/SPEC.md"])

    def test_empty_pr_is_rejected(self) -> None:
        with self.assertRaises(spec_merge.SpecMergeError):
            spec_merge.check_files([])

    def test_path_alias_is_rejected(self) -> None:
        for path in ("./SPEC.md", " SPEC.md", "SPEC.md ", "dir//SPEC.md", "dir/../SPEC.md"):
            with self.subTest(path=path):
                with self.assertRaises(spec_merge.SpecMergeError):
                    spec_merge.check_files([path])


class ChangedFilesTest(unittest.TestCase):
    def test_files_from_api(self) -> None:
        gh = FakeGH(files=["SPEC.md", "README.md"])
        names = spec_merge.file_names(
            spec_merge.changed_files(gh, TARGET, 12, expected_count=2)
        )
        self.assertEqual(names, ["SPEC.md", "README.md"])

    def test_all_pages_are_read(self) -> None:
        files = [f"docs/file-{i}.md" for i in range(250)]
        gh = FakeGH(files=files)
        entries = spec_merge.changed_files(gh, TARGET, 12, expected_count=250)
        self.assertEqual(spec_merge.file_names(entries), files)

    def test_count_mismatch_is_rejected(self) -> None:
        gh = FakeGH(files=[f"docs/file-{i}.md" for i in range(101)])
        with self.assertRaises(spec_merge.SpecMergeError) as ctx:
            spec_merge.changed_files(gh, TARGET, 12, expected_count=100)
        self.assertIn("неполный список файлов", str(ctx.exception))

    def test_non_list_payload_is_rejected(self) -> None:
        class BadGH:
            def get(self, path):
                return {"message": "not a list"}

        with self.assertRaises(spec_merge.SpecMergeError):
            spec_merge.changed_files(BadGH(), TARGET, 12, expected_count=1)

    def test_missing_changed_files_count_is_rejected(self) -> None:
        with self.assertRaises(spec_merge.SpecMergeError):
            spec_merge.pr_changed_files_count({"number": 12})
        with self.assertRaises(spec_merge.SpecMergeError):
            spec_merge.pr_changed_files_count({"changed_files": "1"})


class ScopeTest(unittest.TestCase):
    def test_valid_pr_scope_passes(self) -> None:
        spec_merge.check_pr_scope(make_pr(), TARGET)

    def test_foreign_base_repo_is_rejected(self) -> None:
        with self.assertRaises(spec_merge.SpecMergeError):
            spec_merge.check_pr_scope(
                make_pr(base_repo="free-autonomy-harness/fah-verify"), TARGET
            )

    def test_fork_head_repo_is_rejected(self) -> None:
        with self.assertRaises(spec_merge.SpecMergeError) as ctx:
            spec_merge.check_pr_scope(make_pr(head_repo="attacker/fain"), TARGET)
        self.assertIn("форк", str(ctx.exception))

    def test_unexpected_base_ref_is_rejected(self) -> None:
        with self.assertRaises(spec_merge.SpecMergeError):
            spec_merge.check_pr_scope(make_pr(base_ref="dev"), TARGET)

    def test_untrusted_author_is_rejected(self) -> None:
        with self.assertRaises(spec_merge.SpecMergeError):
            spec_merge.check_pr_scope(
                make_pr(author="random-user", association="NONE"), TARGET
            )

    def test_member_and_trusted_bot_authors_pass(self) -> None:
        spec_merge.check_pr_scope(make_pr(author="nikita", association="OWNER"), TARGET)
        spec_merge.check_pr_scope(
            make_pr(author="free-autonomy-harness-bot[bot]", association="NONE"),
            TARGET,
        )

    def test_repo_allowlist(self) -> None:
        self.assertEqual(spec_merge.check_repo(TARGET), TARGET)
        for repo in (
            "free-autonomy-harness/fah-verify",
            "free-autonomy-harness/fah-manage-settings",
            "attacker/fain",
            "not-a-repo",
        ):
            with self.subTest(repo=repo):
                with self.assertRaises(spec_merge.SpecMergeError):
                    spec_merge.check_repo(repo)


class MergePayloadTest(unittest.TestCase):
    def test_merge_payload_pins_head_sha(self) -> None:
        gh = FakeGH()
        spec_merge.merge_pr(gh, TARGET, 12, head_sha=HEAD_A)
        self.assertEqual(gh.merge_calls[0]["sha"], HEAD_A)

    def test_merge_without_sha_is_rejected(self) -> None:
        with self.assertRaises(spec_merge.SpecMergeError):
            spec_merge.merge_pr(FakeGH(), TARGET, 12, head_sha="")


class HeadChangedBeforeMergeTest(unittest.TestCase):
    class HeadChangesGH(FakeGH):
        """Head меняется ровно перед merge (после guard'ов)."""

        def __init__(self) -> None:
            super().__init__(
                merge_response={
                    "merged": False,
                    "message": "Head branch was modified. Review and try the merge again.",
                }
            )

        def put(self, path: str, data: dict | None = None) -> object:
            if "update-branch" not in path:
                self.pr_kwargs["head_sha"] = HEAD_B  # ветка обновилась
            return super().put(path, data)

    def test_merge_uses_guarded_sha_not_new_head(self) -> None:
        gh = self.HeadChangesGH()
        rc, data = run_main(gh)
        self.assertEqual(rc, 1)
        self.assertFalse(data["merged"])
        # В payload ушёл SHA, на котором прошли guard'ы, а не новый head.
        self.assertEqual(gh.merge_calls[0]["sha"], HEAD_A)


class MainTest(unittest.TestCase):
    def test_merges_spec_only_pr(self) -> None:
        gh = FakeGH()
        rc, data = run_main(gh)
        self.assertEqual(rc, 0)
        self.assertTrue(data["merged"])
        self.assertEqual(data["files"], ["SPEC.md"])
        self.assertEqual(data["head_sha"], HEAD_A)
        self.assertEqual(len(gh.merge_calls), 1)
        self.assertEqual(gh.merge_calls[0]["sha"], HEAD_A)

    def test_refuses_pr_with_code(self) -> None:
        gh = FakeGH(files=["SPEC.md", "src/app.ts"])
        rc, data = run_main(gh)
        self.assertEqual(rc, 1)
        self.assertFalse(data["merged"])
        self.assertIn("src/app.ts", data["reason"])
        self.assertEqual(gh.merge_calls, [])

    def test_refuses_unlisted_repo_before_api(self) -> None:
        gh = FakeGH()
        rc, data = run_main(gh, repo="free-autonomy-harness/fah-verify")
        self.assertEqual(rc, 1)
        self.assertIn("allow-list", data["reason"])
        self.assertEqual(gh.merge_calls, [])

    def test_refuses_fork_pr(self) -> None:
        gh = FakeGH(head_repo="attacker/fain")
        rc, data = run_main(gh)
        self.assertEqual(rc, 1)
        self.assertIn("форк", data["reason"])
        self.assertEqual(gh.merge_calls, [])

    def test_already_merged_pr_is_success(self) -> None:
        gh = FakeGH(state="closed", merged=True)
        rc, data = run_main(gh)
        self.assertEqual(rc, 0)
        self.assertTrue(data["merged"])
        self.assertTrue(data["already_merged"])
        self.assertEqual(gh.merge_calls, [])

    def test_merge_refused_by_github_is_reported(self) -> None:
        gh = FakeGH(
            merge_response={"merged": False, "message": "Base branch was modified"}
        )
        rc, data = run_main(gh)
        self.assertEqual(rc, 1)
        self.assertFalse(data["merged"])
        self.assertIn("Base branch was modified", data["reason"])
        # Не конфликт — rebase даже не пытались.
        self.assertFalse(data.get("rebase_attempted"))
        self.assertEqual(gh.update_branch_calls, [])


class RebaseFakeGH(FakeGH):
    """PR сначала dirty: merge падает 405, update-branch чинит ветку."""

    def __init__(
        self,
        *,
        after_rebase: str,
        merge_responses: list[dict],
        author: str = "free-autonomy-harness-bot[bot]",
        association: str = "NONE",
        heads_after_rebase: list[str] | None = None,
    ) -> None:
        super().__init__(author=author, association=association)
        self.merge_responses = list(merge_responses)
        self.states = ["dirty", after_rebase]
        # Head'ы, которые видит rebase-poll, затем свежий GET после rebase.
        self.heads = list(heads_after_rebase or [HEAD_B, HEAD_B])
        self.update_branch_done = False

    def pr(self, **overrides) -> dict:
        payload = super().pr(**overrides)
        if self.update_branch_done:
            head = self.heads.pop(0) if len(self.heads) > 1 else self.heads[0]
            state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
            payload["head"]["sha"] = head
            payload["mergeable_state"] = state
        return payload

    def put(self, path: str, data: dict | None = None) -> object:
        if "update-branch" in path:
            self.update_branch_done = True
            return super().put(path, data)
        return super().put(path, data)


class RebaseRetryTest(unittest.TestCase):
    def test_conflict_rebase_then_merge(self) -> None:
        """Живой кейс PR sandbox#15: dirty PR, rebase чинит, merge проходит."""
        gh = RebaseFakeGH(
            after_rebase="clean",
            merge_responses=[
                {"merged": False, "message": "Pull Request has merge conflicts"},
                {"merged": True, "sha": MERGED_SHA},
            ],
        )
        rc, data = run_main(gh)
        self.assertEqual(rc, 0)
        self.assertTrue(data["merged"])
        self.assertTrue(data["rebase_attempted"])
        self.assertEqual(gh.update_branch_calls, [{"expected_head_sha": HEAD_A}])
        self.assertEqual(len(gh.merge_calls), 2)
        # После rebase merge идёт на НОВЫЙ head, а не на старый.
        self.assertEqual(gh.merge_calls[1]["sha"], HEAD_B)

    def test_conflict_rebase_fails_comments_and_closes_bot_pr(self) -> None:
        gh = RebaseFakeGH(
            after_rebase="dirty",
            merge_responses=[
                {"merged": False, "message": "Pull Request has merge conflicts"},
            ],
        )
        gh.post = lambda path, data=None: gh.comments.append(  # type: ignore[attr-defined]
            str((data or {}).get("body") or "")
        )
        gh.patch = lambda path, data=None: {"state": "closed"}
        gh.comments = []  # type: ignore[attr-defined]
        rc, data = run_main(gh)
        self.assertEqual(rc, 1)
        self.assertFalse(data["merged"])
        self.assertTrue(data["rebase_attempted"])
        self.assertEqual(len(gh.update_branch_calls), 1)
        self.assertEqual(len(gh.comments), 1)
        self.assertIn("конфликт", gh.comments[0])
        # автор — бот: PR закрыт как устаревший снимок
        self.assertTrue(data.get("closed"))

    def test_conflict_human_pr_commented_not_closed(self) -> None:
        gh = RebaseFakeGH(
            after_rebase="dirty",
            merge_responses=[
                {"merged": False, "message": "Pull Request has merge conflicts"},
            ],
            author="some-human",
            association="MEMBER",
        )
        gh.post = lambda path, data=None: gh.comments.append(  # type: ignore[attr-defined]
            str((data or {}).get("body") or "")
        )
        gh.comments = []  # type: ignore[attr-defined]
        patch_calls = []
        gh.patch = lambda path, data=None: patch_calls.append(path) or {"state": "closed"}
        rc, data = run_main(gh)
        self.assertEqual(rc, 1)
        self.assertFalse(data.get("closed"))
        self.assertEqual(patch_calls, [])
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
        rc, data = run_main(gh)
        self.assertEqual(rc, 1)
        self.assertFalse(data["merged"])
        self.assertIn("src/x.ts", data["reason"])
        self.assertEqual(len(gh.merge_calls), 1)  # второй merge не вызывали

    def test_head_changed_again_after_rebase_is_rejected(self) -> None:
        """Между rebase-poll и merge head успел измениться ещё раз."""
        gh = RebaseFakeGH(
            after_rebase="clean",
            merge_responses=[
                {"merged": False, "message": "Pull Request has merge conflicts"},
            ],
            # poll видит B (дважды), свежий GET после rebase — C.
            heads_after_rebase=[HEAD_B, HEAD_B, HEAD_C],
        )
        rc, data = run_main(gh)
        self.assertEqual(rc, 1)
        self.assertFalse(data["merged"])
        self.assertIn("после rebase", data["reason"])
        self.assertEqual(len(gh.merge_calls), 1)

    def test_scope_rechecked_after_rebase(self) -> None:
        """После rebase PR подменили на форк/чужой base."""
        gh = RebaseFakeGH(
            after_rebase="clean",
            merge_responses=[
                {"merged": False, "message": "Pull Request has merge conflicts"},
            ],
        )
        original_put = gh.put

        def put(path, data=None):
            if "update-branch" in path:
                gh.pr_kwargs["head_repo"] = "attacker/fain"
            return original_put(path, data)

        gh.put = put
        rc, data = run_main(gh)
        self.assertEqual(rc, 1)
        self.assertFalse(data["merged"])
        self.assertIn("форк", data["reason"])
        self.assertEqual(len(gh.update_branch_calls), 1)
        self.assertEqual(len(gh.merge_calls), 1)


def run_main(gh, repo: str = TARGET) -> tuple[int, dict]:
    import io
    import json
    import os
    import tempfile
    from contextlib import redirect_stdout
    from unittest import mock

    clock = [1000.0]

    def fake_sleep(seconds):
        clock[0] += seconds

    with tempfile.TemporaryDirectory() as tmp:
        out_file = str(Path(tmp) / "result.json")
        argv = ["--repo", repo, "--pr", "12", "--out", out_file]
        with mock.patch.dict(os.environ, {"GH_TOKEN": "t"}), mock.patch.object(
            spec_merge, "GitHub", lambda token=None: gh
        ), mock.patch("spec_merge.time.sleep", fake_sleep), mock.patch(
            "spec_merge.time.monotonic", lambda: clock[0]
        ), redirect_stdout(io.StringIO()):
            rc = spec_merge.main(argv)
        data = json.loads(Path(out_file).read_text(encoding="utf-8"))
    return rc, data


if __name__ == "__main__":
    unittest.main()
