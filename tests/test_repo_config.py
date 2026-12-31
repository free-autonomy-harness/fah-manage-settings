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
                    "proxy": "fah-proxy",
                },
            },
        )
        self.assertEqual(
            fah_config._repo_map_digest(
                fah_config.REPO_ANCHOR["owner"], fah_config.REPO_ANCHOR["repos"]
            ),
            fah_config.REPO_MAP_SHA256,
        )

    def test_config_repos_match_anchor_and_pin(self) -> None:
        import yaml

        cfg = yaml.safe_load((ROOT / "fah.config.yml").read_text(encoding="utf-8"))
        self.assertEqual(cfg["owner"], fah_config.REPO_ANCHOR["owner"])
        self.assertEqual(cfg["repos"], fah_config.REPO_ANCHOR["repos"])
        self.assertEqual(cfg["repos"]["proxy"], "fah-proxy")
        self.assertEqual(
            fah_config._repo_map_digest(cfg["owner"], cfg["repos"]),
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

    def test_normalize_repo_aliases(self) -> None:
        cfg = {
            "owner": fah_config.REPO_ANCHOR["owner"],
            "repos": dict(fah_config.REPO_ANCHOR["repos"]),
            "repo_aliases": {
                "free-autonomy-harness/fah-manage-settings-old": "manage",
                "harness-core": "core",
            },
        }
        self.assertEqual(
            fah_config.normalize_repo("free-autonomy-harness/fah-manage-settings-old", cfg),
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(fah_config.normalize_repo("harness-core", cfg), "free-autonomy-harness/fah-core")
        self.assertEqual(fah_config.normalize_repo("owner/fain", cfg), "owner/fain")
        self.assertTrue(fah_config.same_repo("harness-core", "free-autonomy-harness/fah-core", cfg))
        self.assertEqual(
            fah_config.canonical_repo("free-autonomy-harness/fah-manage-settings-old", cfg),
            "free-autonomy-harness/fah-manage-settings",
        )
        bad = dict(cfg, repo_aliases={"free-autonomy-harness/old": "no-such-role"})
        with self.assertRaises(RepoConfigError):
            fah_config.normalize_repo("free-autonomy-harness/old", bad)


if __name__ == "__main__":
    unittest.main()
