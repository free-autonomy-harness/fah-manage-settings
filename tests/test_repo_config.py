"""A-39: пин identity-карты owner/repos (образец STREAM_ANCHOR в core/verify).

Карта живёт в fah.config.yml; REPO_ANCHOR + хеш в scripts/fah_config.py.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import fah_config  # noqa: E402
from fah_config import RepoConfigError  # noqa: E402


class RepoAnchorPinTest(unittest.TestCase):
    def test_anchor_exact_pin(self) -> None:
        self.assertEqual(
            fah_config.REPO_ANCHOR,
            {
                "owner": "free-autonomy-harness",
                "repos": {
                    "core": "fah-core",
                    "manage": "fah-manage-settings",
                    "verify": "fah-verify",
                    "work": "fah-work",
                    "shell": "fah-shell",
                    "docs": "fah-docs",
                    "connection": "fah-connection",
                    "console": "fah-console",
                },
            },
        )
        self.assertEqual(
            fah_config._repo_map_digest(
                fah_config.REPO_ANCHOR["owner"], fah_config.REPO_ANCHOR["repos"]
            ),
            fah_config.REPO_MAP_SHA256,
        )

    def test_no_full_fah_literals_in_scripts(self) -> None:
        for path in sorted((ROOT / "scripts").glob("*.py")):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn(
                "free-autonomy-harness/fah-", text, f"литерал в {path.name}"
            )

    def test_canonical_repo_from_real_config(self) -> None:
        self.assertEqual(fah_config.canonical_owner(), "free-autonomy-harness")
        self.assertEqual(
            fah_config.canonical_repo("manage"),
            "free-autonomy-harness/fah-manage-settings",
        )

    def test_drift_and_unknown_role_raise(self) -> None:
        drift = {
            "owner": "free-autonomy-harness",
            "repos": dict(fah_config.REPO_ANCHOR["repos"], manage="fah-other"),
        }
        with self.assertRaises(RepoConfigError):
            fah_config.canonical_repo("manage", drift)
        with self.assertRaises(RepoConfigError):
            fah_config.canonical_repo("no-such-role")
        with self.assertRaises(RepoConfigError):
            fah_config.canonical_repo("core", {})

    def test_mutated_anchor_raises(self) -> None:
        bad = dict(fah_config.REPO_ANCHOR["repos"], extra="fah-extra")
        with self.assertRaises(RepoConfigError):
            fah_config.validate_repo_anchor(
                {"owner": fah_config.REPO_ANCHOR["owner"], "repos": bad}
            )


if __name__ == "__main__":
    unittest.main()
