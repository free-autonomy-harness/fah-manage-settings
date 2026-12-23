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
import subprocess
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
GUARD = '''"""Guard fixture."""
import unittest


class GuardTest(unittest.TestCase):
    def test_enabled_channels_are_exactly_the_current_open_wave(self) -> None:
        self.assertEqual(
            {cid for cid, p in POLICIES.items() if p.enabled},
            {
                "fah-manage-settings-222",
            },
        )

    def test_required_channels_and_frozen_policy_are_exact(self) -> None:
        self.assertEqual(
            set(POLICIES),
            {
                "fah-manage-settings-222",
            },
        )
'''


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

    def test_audit_run_lines_matches_known_formats(self) -> None:
        old = cg.audit_comment_lines(
            head_sha="a" * 40,
            native_checks=("test",),
            native={"test": "success"},
            mergeable_state="unstable",
            repo=SELF,
            pr=222,
        )
        new = cg.self_audit_comment_lines(pr=222, branch=BRANCH)
        path = self.write(
            "manual-dev-channels.yml",
            manifest_text(
                self_block(comment_lines=old),
                self_block(pr=74, branch="fix/neighbor", comment_lines=new),
                self_block(pr=75, branch="fix/plain", comment_lines=[]),
            ),
        )
        manifest = cg.PolicyManifest(path)
        self.assertEqual(len(old), 3)
        self.assertEqual(manifest.audit_run_lines(CHANNEL_ID), old)
        self.assertEqual(manifest.audit_run_lines("fah-manage-settings-74"), new)
        self.assertIsNone(manifest.audit_run_lines("fah-manage-settings-75"))


class SelfAuditWritePathTest(unittest.TestCase):
    """Write-path: ``_apply_mutation`` принимает осознанное сокращение аудита.

    Self-запись генерится до коммита: старый 3-строчный аудит
    (``Verified head``/``native``/``mergeable_state``) заменяется 2-строчным
    неавторитетным.  Guard не должен считать это потерей данных, но любая
    другая потеря комментариев по-прежнему откатывается.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.git("init", "-q")

    def git(self, *args: str) -> None:
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=self-audit-test",
                "-c",
                "user.email=self-audit@example.invalid",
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

    @staticmethod
    def old_audit(pr: int) -> list[str]:
        return cg.audit_comment_lines(
            head_sha="a" * 40,
            native_checks=("test",),
            native={"test": "success"},
            mergeable_state="unstable",
            repo=SELF,
            pr=pr,
        )

    def generator(self) -> tuple[cg.ChannelGen, Path]:
        neighbor = self_block(
            pr=74, branch="fix/neighbor", comment_lines=self.old_audit(74)
        )
        manifest_path = self.write(
            "manual-dev-channels.yml",
            manifest_text(
                self_block(comment_lines=self.old_audit(222)), neighbor
            ),
        )
        guard_path = self.write("test_guard.py", GUARD)
        return (
            cg.ChannelGen(
                None, cg.PolicyManifest(manifest_path), cg.GuardTest(guard_path)
            ),
            manifest_path,
        )

    def test_apply_mutation_upgrades_three_line_audit(self) -> None:
        gen, manifest_path = self.generator()
        old = gen.manifest.audit_run_lines(CHANNEL_ID)
        self.assertEqual(len(old), 3)
        new = cg.self_audit_comment_lines(pr=222, branch=BRANCH)
        self.assertEqual(len(new), 2)
        updated = gen.manifest.with_verified_comment(CHANNEL_ID, new)
        gen._apply_mutation(
            manifest_text=updated,
            guard_text=gen.guard.text or "",
            expected_enabled={CHANNEL_ID: True},
            blocks_delta=0,
            label="self",
            replaced_comments=old,
            inserted_comments=new,
        )
        # Без отката: на диске ровно намеренный текст.
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), updated)
        after = cg.PolicyManifest(manifest_path)
        block = after.block(CHANNEL_ID)
        block_text = "\n".join(after.lines[block.start : block.end])
        self.assertIn("Self-channel for #222", block_text)
        self.assertNotIn("Verified head", block_text)
        # Соседняя запись старого формата не переписана.
        neighbor = after.block("fah-manage-settings-74")
        neighbor_text = "\n".join(after.lines[neighbor.start : neighbor.end])
        self.assertIn("Verified head", neighbor_text)

    def test_apply_mutation_rejects_other_comment_loss(self) -> None:
        gen, manifest_path = self.generator()
        before = manifest_path.read_text(encoding="utf-8")
        old = gen.manifest.audit_run_lines(CHANNEL_ID)
        new = cg.self_audit_comment_lines(pr=222, branch=BRANCH)
        updated = gen.manifest.with_verified_comment(CHANNEL_ID, new)
        # Симулируем потерю данных: пропала строка аудита соседнего канала.
        neighbor_line = next(line for line in self.old_audit(74) if "#74" in line)
        corrupted = updated.replace(neighbor_line + "\n", "", 1)
        self.assertNotEqual(corrupted, updated)
        with self.assertRaises(cg.ChannelGenError) as ctx:
            gen._apply_mutation(
                manifest_text=corrupted,
                guard_text=gen.guard.text or "",
                expected_enabled={CHANNEL_ID: True},
                blocks_delta=0,
                label="self",
                replaced_comments=old,
                inserted_comments=new,
            )
        self.assertIn("beyond the replaced audit run", str(ctx.exception))
        # Авто-revert: файл байт-в-байт прежний.
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), before)


if __name__ == "__main__":
    unittest.main()
