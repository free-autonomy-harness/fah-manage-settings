"""Self-аудит неавторитетен: снимок head/native/mergeable не утверждается.

Evidence 2026-12-23 (#222): meta-review отверг self-канал policy-PR, потому
что блок ссылался на предыдущий head, ``mergeable_state=blocked`` и
``native test=queued``.  Причина по построению: self-запись генерится ДО
коммита в ветку PR, поэтому её снимок всегда описывает предыдущий head, а
live exact head всё равно перепроверяет trusted merger.  Новый комментарий
фиксирует только факт генерации и явно снимает с себя авторитетность;
периметр канала (repository/base/head_ref/native/allowed_paths/enabled) и
проверки merger'а не меняются.
"""
from __future__ import annotations

import datetime
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import channel_gen as cg  # noqa: E402
import manual_dev_merge as mdm  # noqa: E402

SELF = "free-autonomy-harness/fah-manage-settings"
BRANCH = "fix/self-channel-audit-nonauthoritative"
CHANNEL_ID = "fah-manage-settings-222"


def self_block(
    *,
    pr: int = 222,
    branch: str = BRANCH,
    comment_lines: list[str] | None = None,
) -> str:
    """Блок self-канала ровно в той форме, которую рендерит ``self``."""
    return cg.render_channel_block(
        channel_id=f"fah-manage-settings-{pr}",
        enabled=True,
        repository=SELF,
        base_ref="main",
        head_ref=branch,
        pr=pr,
        native_checks=("test",),
        allowed_paths=list(cg.POLICY_PR_PATHS),
        comment_lines=(
            cg.self_audit_comment_lines(pr=pr, branch=branch)
            if comment_lines is None
            else comment_lines
        ),
    )


def manifest_text(*blocks: str) -> str:
    return (
        "version: 1\nowner: free-autonomy-harness\nchannels:\n"
        + "\n\n".join(blocks)
        + "\n"
    )


class SelfAuditCommentTest(unittest.TestCase):
    def write(self, name: str, text: str) -> Path:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_new_self_comment_makes_no_head_native_mergeable_claims(self) -> None:
        text = "\n".join(cg.self_audit_comment_lines(pr=222, branch=BRANCH))
        for stale in (
            "Verified head",
            "native test=",
            "mergeable_state=",
            "queued",
            "blocked",
        ):
            self.assertNotIn(stale, text)
        self.assertIn(f"Self-channel for #222 {BRANCH}", text)
        self.assertIn(f"generated_at {datetime.date.today().isoformat()}", text)
        self.assertIn("validated live by the trusted merger", text)
        self.assertIn("not authoritative", text)

    def test_new_self_comment_respects_line_budget(self) -> None:
        for branch in (BRANCH, "fix/" + "x" * 120):
            with self.subTest(branch_len=len(branch)):
                lines = cg.self_audit_comment_lines(pr=222, branch=branch)
                self.assertTrue(lines)
                for line in lines:
                    self.assertTrue(line.startswith("    # "))
                    self.assertLessEqual(len(line), cg.AUDIT_LINE_LIMIT)

    def test_generated_channel_passes_new_self_channel_shape(self) -> None:
        path = self.write("manual-dev-channels.yml", manifest_text(self_block()))
        policy = mdm.load_policy(path)[CHANNEL_ID]
        # Форма новой self-записи для merger'а не изменилась.
        self.assertEqual(mdm._new_self_channel_shape_problems(policy, BRANCH), [])
        self.assertEqual(policy.repository, SELF)
        self.assertEqual(policy.base_ref, "main")
        self.assertEqual(policy.head_ref, BRANCH)
        self.assertEqual(policy.pr, 222)
        self.assertTrue(policy.enabled)
        self.assertEqual(policy.native_checks, ("test",))
        self.assertEqual(
            tuple(sorted(policy.allowed_paths or ())),
            tuple(sorted(cg.POLICY_PR_PATHS)),
        )

    def test_generated_channel_keeps_channel_counters(self) -> None:
        # Комментарий не создаёт и не удаляет каналы: счётчики до/после
        # обновления аудита совпадают.
        path = self.write(
            "manual-dev-channels.yml",
            manifest_text(
                self_block(pr=74, branch="fix/old-audit"),
                self_block(pr=222),
            ),
        )
        manifest = cg.PolicyManifest(path)
        self.assertEqual(manifest.raw_ids(), ["fah-manage-settings-74", CHANNEL_ID])
        self.assertEqual(len(mdm.load_policy(path)), 2)
        updated = manifest.with_verified_comment(
            CHANNEL_ID, cg.self_audit_comment_lines(pr=222, branch=BRANCH)
        )
        path.write_text(updated, encoding="utf-8")
        after = cg.PolicyManifest(path)
        self.assertEqual(after.raw_ids(), manifest.raw_ids())
        self.assertEqual(len(mdm.load_policy(path)), 2)

    def test_update_replaces_new_format_comment_idempotently(self) -> None:
        path = self.write("manual-dev-channels.yml", manifest_text(self_block()))
        manifest = cg.PolicyManifest(path)
        comment = cg.self_audit_comment_lines(pr=222, branch=BRANCH)
        # Тот же день и та же ветка: обновление не меняет ни байта.
        once = manifest.with_verified_comment(CHANNEL_ID, comment)
        self.assertEqual(once, manifest.text)
        twice = cg.PolicyManifest.from_text(once, path).with_verified_comment(
            CHANNEL_ID, comment
        )
        # Повтор не плодит дублей и не удаляет строки run'а.
        self.assertEqual(twice, once)

    def test_wrapped_new_format_run_is_recognized_for_update(self) -> None:
        long_branch = "fix/" + "y" * 110
        path = self.write(
            "manual-dev-channels.yml", manifest_text(self_block(branch=long_branch))
        )
        manifest = cg.PolicyManifest(path)
        comment = cg.self_audit_comment_lines(pr=222, branch=long_branch)
        self.assertGreater(len(comment), 1)
        self.assertEqual(manifest.with_verified_comment(CHANNEL_ID, comment), manifest.text)

    def test_update_upgrades_old_verified_head_comment(self) -> None:
        old = cg.audit_comment_lines(
            head_sha="a" * 40,
            native_checks=("test",),
            native={"test": "queued"},
            mergeable_state="blocked",
            repo=SELF,
            pr=222,
        )
        neighbor = self_block(pr=74, branch="fix/neighbor", comment_lines=old)
        path = self.write(
            "manual-dev-channels.yml",
            manifest_text(self_block(comment_lines=old), neighbor),
        )
        updated = cg.PolicyManifest(path).with_verified_comment(
            CHANNEL_ID, cg.self_audit_comment_lines(pr=222, branch=BRANCH)
        )
        after = cg.PolicyManifest.from_text(updated, path)
        block = after.block(CHANNEL_ID)
        self.assertIsNotNone(block)
        block_text = "\n".join(after.lines[block.start : block.end])
        self.assertNotIn("mergeable_state=blocked", block_text)
        self.assertNotIn("native test=queued", block_text)
        self.assertIn("Self-channel for #222", block_text)
        # Исторические записи соседних каналов не переписываются.
        self.assertIn(neighbor, updated)


if __name__ == "__main__":
    unittest.main()
