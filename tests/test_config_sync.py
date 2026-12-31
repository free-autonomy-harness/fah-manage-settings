"""config_sync: копирование shared-карты manage -> остальные репо (A-39)."""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import config_sync  # noqa: E402

OLD_DIGEST = "0" * 64


def _shared(owner: str, manage_name: str) -> dict:
    return {
        "owner": owner,
        "repos": {
            "core": "fah-core",
            "manage": manage_name,
            "verify": "fah-verify",
            "work": "fah-work",
            "shell": "fah-shell",
            "docs": "fah-docs",
            "connection": "fah-connection",
            "console": "fah-console",
            "proxy": "fah-proxy",
        },
        "repo_aliases": {"old-owner/fah-manage-settings": "manage"},
    }


def _loader_text(owner: str, repos: dict[str, str], digest: str) -> str:
    roles = "\n".join(f'        "{r}": "{n}",' for r, n in repos.items())
    return (
        'REPO_ANCHOR = {\n'
        f'    "owner": "{owner}",\n'
        '    "repos": {\n'
        f"{roles}\n"
        "    },\n"
        "}\n"
        "REPO_MAP_SHA256 = (\n"
        f'    "{digest}"\n'
        ")\n"
    )


def _make_target(base: Path, shared: dict, *, with_loader: bool = True) -> Path:
    target = base / "target"
    (target / "scripts").mkdir(parents=True)
    (target / "tests").mkdir()
    (target / "fah.config.yml").write_text(
        config_sync.render_shared_block(shared) + "\nproviders:\n  nvidia:\n    limit: 5\n",
        encoding="utf-8",
    )
    if with_loader:
        (target / "scripts" / "common.py").write_text(
            _loader_text(shared["owner"], shared["repos"], OLD_DIGEST), encoding="utf-8"
        )
        (target / "tests" / "test_repo_config.py").write_text(
            _loader_text(shared["owner"], shared["repos"], OLD_DIGEST)
            + f'self.assertEqual(x, "{shared["owner"]}/{shared["repos"]["manage"]}")\n',
            encoding="utf-8",
        )
    return target


class ConfigSyncTest(unittest.TestCase):
    def test_apply_rewrites_config_pin_anchor_and_literals(self) -> None:
        old = _shared("old-owner", "fah-manage-settings")
        new = _shared("free-autonomy-harness", "fah-manage")
        with tempfile.TemporaryDirectory() as tmp:
            target = _make_target(Path(tmp), old)
            self.assertTrue(config_sync.check_target(target, new, "core"))
            changed = config_sync.apply_target(target, new, "core")
            self.assertEqual(
                changed,
                ["fah.config.yml", "scripts/common.py", "tests/test_repo_config.py"],
            )
            self.assertEqual(config_sync.check_target(target, new, "core"), [])
            text = (target / "fah.config.yml").read_text(encoding="utf-8")
            self.assertIn("providers:\n  nvidia:\n    limit: 5\n", text)
            self.assertIn("repo_aliases:\n  old-owner/fah-manage-settings: manage\n", text)
            loader = (target / "scripts" / "common.py").read_text(encoding="utf-8")
            expected = hashlib.sha256(
                json.dumps(
                    {"owner": new["owner"], "repos": new["repos"]},
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            self.assertIn(f'"{expected}"', loader)
            self.assertIn('"manage": "fah-manage"', loader)
            test_text = (target / "tests" / "test_repo_config.py").read_text(encoding="utf-8")
            self.assertIn('"free-autonomy-harness/fah-manage"', test_text)
            self.assertNotIn("old-owner/fah-manage-settings\"", test_text)
            # Идемпотентность: второй apply ничего не меняет.
            self.assertEqual(config_sync.apply_target(target, new, "core"), [])

    def test_anchor_replace_scoped_to_anchor_block(self) -> None:
        # Регрессия: одноимённый ключ ДО якоря (TARGET_ALIAS_DRIFT в core)
        # синк трогать не должен, а check — не считать дрейфом якоря.
        old = _shared("old-owner", "fah-manage-settings")
        new = _shared("free-autonomy-harness", "fah-manage")
        with tempfile.TemporaryDirectory() as tmp:
            target = _make_target(Path(tmp), old)
            loader = target / "scripts" / "common.py"
            loader.write_text(
                'DRIFT = {"connection": "integrations"}\n' + loader.read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            config_sync.apply_target(target, new, "core")
            text = loader.read_text(encoding="utf-8")
            self.assertIn('DRIFT = {"connection": "integrations"}', text)
            self.assertEqual(config_sync.check_target(target, new, "core"), [])

    def test_scalar_extras_propagate_and_remove(self) -> None:
        base = _shared("free-autonomy-harness", "fah-manage")
        with_extras = dict(base, extras={"sync_test": 2})
        with tempfile.TemporaryDirectory() as tmp:
            target = _make_target(Path(tmp), base, with_loader=False)
            config_sync.apply_target(target, with_extras, "console")
            text = (target / "fah.config.yml").read_text(encoding="utf-8")
            self.assertIn("sync_test: 2\n", text)
            self.assertEqual(config_sync.check_target(target, with_extras, "console"), [])
            config_sync.apply_target(target, base, "console")
            text = (target / "fah.config.yml").read_text(encoding="utf-8")
            self.assertNotIn("sync_test", text)
            self.assertEqual(config_sync.check_target(target, base, "console"), [])

    def test_api_keys_and_model_templates_propagate(self) -> None:
        base = _shared("free-autonomy-harness", "fah-manage")
        with_sections = dict(
            base,
            api_keys={
                "NVIDIA_API_KEY": {"from": 1, "to": 16, "selection": "random"},
            },
            model_templates={
                "nemotron": {
                    "provider": "nvidia",
                    "model": "nvidia/nemotron-3-ultra-550b-a55b",
                    "api_key_family": "NVIDIA_API_KEY",
                }
            },
        )
        with tempfile.TemporaryDirectory() as tmp:
            target = _make_target(Path(tmp), base, with_loader=False)
            config_sync.apply_target(target, with_sections, "console")
            text = (target / "fah.config.yml").read_text(encoding="utf-8")
            self.assertIn(
                "api_keys:\n  NVIDIA_API_KEY:\n    from: 1\n    to: 16\n    selection: random\n",
                text,
            )
            self.assertIn("model_templates:\n  nemotron:\n", text)
            self.assertIn("    api_key_family: NVIDIA_API_KEY\n", text)
            self.assertEqual(
                config_sync.check_target(target, with_sections, "console"), []
            )
            config_sync.apply_target(target, base, "console")
            text = (target / "fah.config.yml").read_text(encoding="utf-8")
            self.assertNotIn("api_keys", text)
            self.assertNotIn("model_templates", text)

    def test_unmigrated_loader_is_skipped(self) -> None:
        # Репо без REPO_ANCHOR в лоадере (A-39 ещё не смержен в его main):
        # apply пропускает цель целиком, check докладывает проблемой.
        old = _shared("old-owner", "fah-manage-settings")
        new = _shared("free-autonomy-harness", "fah-manage")
        with tempfile.TemporaryDirectory() as tmp:
            target = _make_target(Path(tmp), old)
            loader = target / "scripts" / "common.py"
            loader.write_text("# старый лоадер без якоря\n", encoding="utf-8")
            before = (target / "fah.config.yml").read_text(encoding="utf-8")
            self.assertEqual(config_sync.apply_target(target, new, "core"), [])
            self.assertEqual(
                (target / "fah.config.yml").read_text(encoding="utf-8"), before
            )
            problems = config_sync.check_target(target, new, "core")
            self.assertTrue(any("REPO_ANCHOR" in p for p in problems), problems)

    def test_loader_less_role_only_config(self) -> None:
        old = _shared("old-owner", "fah-manage-settings")
        new = _shared("free-autonomy-harness", "fah-manage")
        with tempfile.TemporaryDirectory() as tmp:
            target = _make_target(Path(tmp), old, with_loader=False)
            changed = config_sync.apply_target(target, new, "console")
            self.assertEqual(changed, ["fah.config.yml"])
            self.assertEqual(config_sync.check_target(target, new, "console"), [])

    def test_immune_review_is_per_repo_and_not_synced(self) -> None:
        # immune_review -- per-repo секция (mirror fah-verify): config_sync её
        # не разносит и не вырезает у целей.
        base = _shared("free-autonomy-harness", "fah-manage")
        with tempfile.TemporaryDirectory() as tmp:
            target = _make_target(Path(tmp), base, with_loader=False)
            cfg = target / "fah.config.yml"
            cfg.write_text(
                cfg.read_text(encoding="utf-8")
                + "\nimmune_review:\n  enabled: true\n",
                encoding="utf-8",
            )
            config_sync.apply_target(target, base, "console")
            text = cfg.read_text(encoding="utf-8")
            self.assertIn("immune_review:\n  enabled: true\n", text)
            self.assertEqual(config_sync.check_target(target, base, "console"), [])

    def test_proxy_role_in_roles_targets_and_manage_config(self) -> None:
        # Роль proxy (fah-proxy) в ROLES, TARGETS и repos-карте manage.
        import yaml

        self.assertIn("proxy", config_sync.ROLES)
        self.assertEqual(config_sync.TARGETS["proxy"], (None, None))
        self.assertEqual(set(config_sync.TARGETS), set(config_sync.ROLES))
        cfg = yaml.safe_load((ROOT / "fah.config.yml").read_text(encoding="utf-8"))
        self.assertEqual(cfg["owner"], "free-autonomy-harness")
        self.assertEqual(set(cfg["repos"]), set(config_sync.ROLES))
        self.assertEqual(cfg["repos"]["proxy"], "fah-proxy")
        self.assertEqual(cfg["repos"]["console"], "fah-console")
        # load_shared принимает карту с proxy и отвергает её отсутствие.
        shared = _shared("free-autonomy-harness", "fah-manage-settings")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fah.config.yml"
            path.write_text(
                config_sync.render_shared_block(shared) + "\nproviders: {}\n",
                encoding="utf-8",
            )
            validated = config_sync.load_shared(path)
            self.assertEqual(validated["repos"], shared["repos"])
            self.assertEqual(validated["repos"]["proxy"], "fah-proxy")
            no_proxy = dict(shared, repos={
                r: n for r, n in shared["repos"].items() if r != "proxy"
            })
            path.write_text(config_sync.render_shared_block(no_proxy), encoding="utf-8")
            with self.assertRaises(config_sync.ConfigSyncError):
                config_sync.load_shared(path)

    def test_check_fake_repo_set_with_proxy_passes(self) -> None:
        shared = {
            "owner": config_sync.REPO_ANCHOR["owner"],
            "repos": dict(config_sync.REPO_ANCHOR["repos"]),
        }
        self.assertIn("proxy", shared["repos"])
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for role, (loader_rel, test_rel) in config_sync.TARGETS.items():
                target = base / role
                target.mkdir()
                (target / "fah.config.yml").write_text(
                    config_sync.render_shared_block(shared) + "\nproviders: {}\n",
                    encoding="utf-8",
                )
                if loader_rel is not None:
                    assert test_rel is not None
                    (target / loader_rel).parent.mkdir(parents=True, exist_ok=True)
                    (target / loader_rel).write_text(
                        _loader_text(
                            shared["owner"], shared["repos"], config_sync.map_digest(shared)
                        ),
                        encoding="utf-8",
                    )
                    (target / test_rel).parent.mkdir(parents=True, exist_ok=True)
                    (target / test_rel).write_text("", encoding="utf-8")
                self.assertEqual(config_sync.check_target(target, shared, role), [], role)
            proxy_dir = base / "proxy"
            self.assertFalse((proxy_dir / "scripts").exists())
            self.assertEqual(config_sync.apply_target(proxy_dir, shared, "proxy"), [])

    def test_load_shared_rejects_bad_roles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fah.config.yml"
            path.write_text("owner: o\nrepos:\n  core: fah-core\n", encoding="utf-8")
            with self.assertRaises(config_sync.ConfigSyncError):
                config_sync.load_shared(path)

    def test_review_fix_is_per_repo_top(self) -> None:
        self.assertIn("review_fix", config_sync._PER_REPO_TOP)
        self.assertNotIn("review_fix", config_sync._SHARED_TOP)
        self.assertNotIn("review_fix", config_sync._SHARED_SECTIONS)

    def test_load_shared_real_manage_config(self) -> None:
        # Регрессия: review_fix в живом fah.config.yml валил load_shared
        # («top-level 'review_fix' не скаляр и не shared»).
        shared = config_sync.load_shared(ROOT / "fah.config.yml")
        self.assertEqual(shared["owner"], "free-autonomy-harness")
        self.assertIn("manage", shared["repos"])
        self.assertNotIn("review_fix", shared.get("extras") or {})

    def test_load_shared_still_rejects_unknown_non_scalar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fah.config.yml"
            path.write_text(
                (ROOT / "fah.config.yml").read_text(encoding="utf-8")
                + "\nunknown_section:\n  nested: true\n",
                encoding="utf-8",
            )
            with self.assertRaises(config_sync.ConfigSyncError) as ctx:
                config_sync.load_shared(path)
        self.assertIn("unknown_section", str(ctx.exception))

    def test_review_fix_section_is_preserved_not_synced(self) -> None:
        source = config_sync.load_shared(ROOT / "fah.config.yml")
        with tempfile.TemporaryDirectory() as tmp:
            target = _make_target(Path(tmp), _shared(
                "free-autonomy-harness", "fah-manage-settings"
            ), with_loader=False)
            config = target / "fah.config.yml"
            config.write_text(
                config.read_text(encoding="utf-8")
                + "review_fix:\n  HARNESS_REVIEW_FIX_ACTIVE_TTL_MINUTES: 45\n",
                encoding="utf-8",
            )
            config_sync.apply_target(target, source, "console")
            text = config.read_text(encoding="utf-8")
            self.assertIn(
                "review_fix:\n  HARNESS_REVIEW_FIX_ACTIVE_TTL_MINUTES: 45\n", text
            )
            self.assertEqual(config_sync.check_target(target, source, "console"), [])


class PerRepoSectionsAndNewRoleTest(unittest.TestCase):
    def test_target_per_repo_sections_load_and_survive(self) -> None:
        # Per-repo секции целей (operators/triage/issue_watcher/harness2/
        # test_user) не роняют load_shared и не вырезаются apply_target.
        base = _shared("free-autonomy-harness", "fah-manage-settings")
        with tempfile.TemporaryDirectory() as tmp:
            target = _make_target(Path(tmp), base, with_loader=False)
            cfg = target / "fah.config.yml"
            cfg.write_text(
                cfg.read_text(encoding="utf-8")
                + "operators:\n  - beassaf01\n"
                + "triage:\n  enabled: true\n"
                + "harness2:\n  enabled: false\n",
                encoding="utf-8",
            )
            config_sync.apply_target(target, base, "console")
            text = cfg.read_text(encoding="utf-8")
            for line in ("operators:", "  - beassaf01", "triage:", "harness2:"):
                self.assertIn(line, text)
            self.assertEqual(config_sync.check_target(target, base, "console"), [])

    def test_replace_anchor_adds_new_role(self) -> None:
        # Новая роль в карте (proxy) добавляется в REPO_ANCHOR загрузчика,
        # а не роняет синк «anchor: нет роли proxy».
        old = {"owner": "free-autonomy-harness",
               "repos": {r: n for r, n in
                         _shared("free-autonomy-harness", "fah-manage-settings")["repos"].items()
                         if r != "proxy"}}
        new = _shared("free-autonomy-harness", "fah-manage-settings")
        text = _loader_text(old["owner"], old["repos"], "deadbeef")
        out = config_sync._replace_anchor(text, new)
        self.assertIn('"proxy": "fah-proxy"', out)
        self.assertIn('"console": "fah-console"', out)
        # и apply_target на конфиге с loader-ом проходит
        with tempfile.TemporaryDirectory() as tmp:
            target = _make_target(Path(tmp), old)
            changed = config_sync.apply_target(target, new, "core")
            self.assertIn("scripts/common.py", changed)
            self.assertEqual(config_sync.check_target(target, new, "core"), [])
            loader = (target / "scripts" / "common.py").read_text(encoding="utf-8")
            self.assertIn('"proxy": "fah-proxy"', loader)


class InsertAnchorRoleShapeTest(unittest.TestCase):
    def test_insert_goes_inside_repos_dict_not_top_level(self) -> None:
        text = _loader_text(
            "free-autonomy-harness",
            {"core": "fah-core", "console": "fah-console"},
            "deadbeef",
        )
        out = config_sync._replace_anchor(
            text,
            _shared("free-autonomy-harness", "fah-manage-settings"),
        )
        self.assertIn('"repos": {', out)
        # роль внутри repos: до закрывающей скобки repos-словаря
        repos_at = out.index('"repos": {')
        close = out.index("}", repos_at)
        self.assertIn('"proxy": "fah-proxy"', out[repos_at:close])
        # и блок остаётся валидным Python-словарём
        ns: dict = {}
        block = out[out.index("REPO_ANCHOR = {"):out.index("REPO_MAP_SHA256")]
        exec(block, ns)
        self.assertEqual(ns["REPO_ANCHOR"]["repos"]["proxy"], "fah-proxy")
        self.assertNotIn("proxy", [k for k in ns["REPO_ANCHOR"] if k != "repos"])


if __name__ == "__main__":
    unittest.main()
