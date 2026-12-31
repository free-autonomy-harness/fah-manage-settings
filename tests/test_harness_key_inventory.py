"""A-37: динамический inventory ключей и слотов.

Контракт:
- inventory имён строится из фактически настроенных имён окружения
  (``NVIDIA_API_KEY`` + ``_1.._16``, ``SUBQ_API_KEY`` + ``_2.._16``);
- число слотов = сумма декларативных ``providers.<name>.limit`` из
  ``fah.config.yml`` по живым ключам (не константа в коде);
- значения ключей никогда не попадают в отчёт/вывод/ошибку;
- пустой набор ключей сохраняет прежний коридор ``HARNESS_KEY_SLOTS``.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import harness_config as hc  # noqa: E402
import key_inventory as ki  # noqa: E402

CANONICAL = ROOT / "fah.config.yml"
HARNESS = ROOT / "harness.yml"
MARKER = "LEAKMARK-do-not-print"

CONFIG_HEAD = "version: 1\nproviders:\n"


def write_config(root: Path, body: str) -> Path:
    path = root / "fah.config.yml"
    path.write_text(body, encoding="utf-8")
    return path


class ConfigLoadTest(unittest.TestCase):
    def test_canonical_config_declares_allowlist_and_limits(self) -> None:
        data = yaml.safe_load(CANONICAL.read_text(encoding="utf-8"))
        providers = data["providers"]
        # Владелец 31.12: providers.subq удалён из shipped-конфига целиком.
        self.assertEqual(set(providers), {"nvidia"})
        self.assertEqual(providers["nvidia"]["secret"], "NVIDIA_API_KEY")
        self.assertEqual(providers["nvidia"]["numbered"], {"from": 1, "to": 16})
        self.assertEqual(providers["nvidia"]["limit"], 5)
        # В конфиге только имена/числа: полей со значениями секретов нет.
        text = json.dumps(data).lower()
        for forbidden in ("token", "value", "password"):
            self.assertNotIn(forbidden, text)

    def test_canonical_config_models_snap_is_declarative(self) -> None:
        # models.snap -- конфиг decision-клиента (Nemotron): только
        # несекретные поля; key_env -- ИМЯ переменной, значения ключа в файле нет.
        data = yaml.safe_load(CANONICAL.read_text(encoding="utf-8"))
        snap = data["models"]["snap"]
        self.assertEqual(
            set(snap),
            {"provider", "base_url", "key_env", "model", "timeout", "queue"},
        )
        self.assertEqual(snap["provider"], "nvidia")
        self.assertTrue(snap["base_url"].startswith("https://"))
        self.assertEqual(snap["key_env"], "NVIDIA_API_KEY")
        self.assertEqual(snap["model"], "nvidia/nemotron-3-ultra-550b-a55b")
        # Только имя переменной (UPPER_SNAKE), не значение ключа.
        self.assertRegex(snap["key_env"], r"^[A-Z][A-Z0-9_]*$")
        self.assertNotIn("api_key", snap)

    def test_models_top_level_key_is_allowed(self) -> None:
        # #88-allowlist: models.<alias> не должен валить inventory как
        # unknown top-level key (его читает decision-клиент, не inventory).
        with tempfile.TemporaryDirectory() as tmp:
            path = write_config(
                Path(tmp),
                "version: 1\nmodels:\n  snap:\n    provider: subq\nproviders: {}\n",
            )
            self.assertEqual(ki.load_providers(path), ())

    def test_missing_or_garbage_models_section_does_not_break_inventory(self) -> None:
        # Деградация: Snap-конфига нет, он пуст или в нём мусорное имя ключа --
        # inventory работает по providers как раньше и не падает.
        for models in (
            "",
            "models: {}\n",
            "models:\n  snap:\n    key_env: not-a-name\n",
        ):
            with self.subTest(models=models):
                with tempfile.TemporaryDirectory() as tmp:
                    path = write_config(
                        Path(tmp),
                        "version: 1\n"
                        + models
                        + "providers:\n  nvidia:\n    secret: NVIDIA_API_KEY\n"
                        "    numbered: {from: 1, to: 1}\n    limit: 1\n",
                    )
                    providers = ki.load_providers(path)
                self.assertEqual([provider.name for provider in providers], ["nvidia"])

    def test_unknown_top_level_key_still_fails_closed(self) -> None:
        # Allowlist models не ослабляет fail-closed: любой другой ключ -- ошибка.
        with tempfile.TemporaryDirectory() as tmp:
            path = write_config(
                Path(tmp),
                "version: 1\nmodels:\n  snap: {}\nproviders: {}\nkeys: []\n",
            )
            with self.assertRaises(ki.KeyInventoryError) as ctx:
                ki.load_providers(path)
        self.assertIn("unknown top-level key", str(ctx.exception))

    def test_canonical_providers_load(self) -> None:
        providers = {provider.name: provider for provider in ki.load_providers(CANONICAL)}
        # Владелец 31.12: providers.subq удалён из shipped-конфига целиком.
        self.assertEqual(set(providers), {"nvidia"})
        self.assertEqual(providers["nvidia"].candidates()[0], "NVIDIA_API_KEY")
        self.assertEqual(providers["nvidia"].candidates()[-1], "NVIDIA_API_KEY_16")

    def test_merge_retry_section_is_allowed_and_secret_free(self) -> None:
        # PR-M1: top-level merge: (имена env + дефолты) не должен валить
        # inventory и не несёт секретов.
        data = yaml.safe_load(CANONICAL.read_text(encoding="utf-8"))
        self.assertIn("merge", data)
        merge_text = json.dumps(data["merge"]).lower()
        for forbidden in ("token", "password", "secret", "value"):
            self.assertNotIn(forbidden, merge_text)
        self.assertTrue(ki.load_providers(CANONICAL))

    def test_unconfirmed_label_section_is_allowed_and_secret_free(self) -> None:
        # План 1.2: top-level unconfirmed: (имя env + дефолт лейбла PR) не
        # должен валить inventory и не несёт секретов.
        data = yaml.safe_load(CANONICAL.read_text(encoding="utf-8"))
        self.assertIn("unconfirmed", data)
        self.assertTrue(ki.load_providers(CANONICAL))
        text = json.dumps(data["unconfirmed"]).lower()
        for forbidden in ("token", "password", "secret"):
            self.assertNotIn(forbidden, text)

    def test_immune_review_section_is_allowed_and_secret_free(self) -> None:
        # immune_review (mirror fah-verify, Harness2 decision panel) -- только
        # декларативный bool, не должен валить inventory и не несёт секретов.
        data = yaml.safe_load(CANONICAL.read_text(encoding="utf-8"))
        self.assertEqual(data.get("immune_review"), {"enabled": True})
        self.assertTrue(ki.load_providers(CANONICAL))

    def test_harness_yml_parses(self) -> None:
        data = yaml.safe_load(HARNESS.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], "1")
        self.assertIn("repos", data)

    def test_harness_yml_keeps_key_slots_until_dispatch_is_dynamic(self) -> None:
        # fah-core#329 ещё не смержена: dispatch читает vars.HARNESS_KEY_SLOTS,
        # поэтому переменная остаётся управляемой, пока inventory не подключён.
        data = yaml.safe_load(HARNESS.read_text(encoding="utf-8"))
        entry = (data.get("variables") or {})["HARNESS_KEY_SLOTS"]
        self.assertEqual(
            entry, {"value": "1", "scope": "repo", "repos": ["work"]}
        )

    def test_harness_yml_does_not_duplicate_numbered_inventory(self) -> None:
        data = yaml.safe_load(HARNESS.read_text(encoding="utf-8"))
        secrets = (data.get("impure") or {}).get("secrets") or []
        numbered = {f"NVIDIA_API_KEY_{n}" for n in range(2, 17)}
        self.assertEqual(
            [
                name
                for name in secrets
                if name.startswith("SUBQ_API_KEY") or name in numbered
            ],
            [],
        )

    def test_harness_yml_still_valid(self) -> None:
        loaded = hc.load_strict(HARNESS.read_bytes())
        config = hc.validate_config(
            loaded.data, runtime_owner="free-autonomy-harness", marks=loaded.marks
        )
        self.assertIn("HARNESS_MANAGE_REPO", config.variables)
        self.assertTrue(config.impure.manual_actions)


class ConfigErrorTest(unittest.TestCase):
    def assert_error(self, body: str, *needles: str, marker: str = "") -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = write_config(Path(tmp), body)
            with self.assertRaises(ki.KeyInventoryError) as ctx:
                ki.load_providers(path)
        message = str(ctx.exception)
        for needle in needles:
            self.assertIn(needle, message)
        if marker:
            self.assertNotIn(marker, message)

    def test_missing_limit(self) -> None:
        self.assert_error(
            CONFIG_HEAD
            + "  nvidia:\n    secret: NVIDIA_API_KEY\n"
            "    numbered: {from: 1, to: 16}\n",
            "providers.nvidia.limit",
        )

    def test_limit_zero(self) -> None:
        self.assert_error(
            CONFIG_HEAD
            + "  nvidia:\n    secret: NVIDIA_API_KEY\n"
            "    numbered: {from: 1, to: 1}\n    limit: 0\n",
            "providers.nvidia.limit",
        )

    def test_limit_value_is_never_echoed(self) -> None:
        self.assert_error(
            CONFIG_HEAD
            + f"  nvidia:\n    secret: NVIDIA_API_KEY\n"
            f"    numbered: {{from: 1, to: 1}}\n    limit: {MARKER}\n",
            "providers.nvidia.limit",
            marker=MARKER,
        )

    def test_reversed_range(self) -> None:
        self.assert_error(
            CONFIG_HEAD
            + "  nvidia:\n    secret: NVIDIA_API_KEY\n"
            "    numbered: {from: 3, to: 2}\n    limit: 1\n",
            "from must be <= to",
        )

    def test_bad_secret_name(self) -> None:
        self.assert_error(
            CONFIG_HEAD
            + "  nvidia:\n    secret: nvidia_api_key\n"
            "    numbered: {from: 1, to: 1}\n    limit: 1\n",
            "providers.nvidia.secret",
        )

    def test_duplicate_base_name(self) -> None:
        self.assert_error(
            CONFIG_HEAD
            + "  a:\n    secret: NVIDIA_API_KEY\n    numbered: {from: 1, to: 1}\n    limit: 1\n"
            "  b:\n    secret: NVIDIA_API_KEY\n    numbered: {from: 2, to: 2}\n    limit: 1\n",
            "duplicate base name",
        )

    def test_unknown_provider_key(self) -> None:
        self.assert_error(
            CONFIG_HEAD
            + "  nvidia:\n    secret: NVIDIA_API_KEY\n"
            "    numbered: {from: 1, to: 1}\n    limit: 1\n    queue: issue\n",
            "unknown key",
        )

    def test_unknown_top_level_key(self) -> None:
        self.assert_error("version: 1\nproviders: {}\nkeys: []\n", "unknown top-level key")


class InventoryTest(unittest.TestCase):
    def setUp(self) -> None:
        # Синтетический конфиг: shipped fah.config.yml providers.subq больше
        # не объявляет (владелец 31.12); machinery inventory (в т.ч. нумерация
        # subq с _2) тестируется на явной декларации обоих провайдеров.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.providers = ki.load_providers(
            write_config(
                Path(tmp.name),
                CONFIG_HEAD
                + "  nvidia:\n    secret: NVIDIA_API_KEY\n"
                "    numbered: {from: 1, to: 16}\n    limit: 5\n"
                + "  subq:\n    secret: SUBQ_API_KEY\n"
                "    numbered: {from: 2, to: 16}\n    limit: 5\n",
            )
        )

    @staticmethod
    def provider(inventory: ki.KeyInventory, name: str) -> ki.ProviderInventory:
        return next(item for item in inventory.providers if item.name == name)

    def test_sees_base_and_numbered_keys(self) -> None:
        inventory = ki.discover(
            self.providers,
            {
                "NVIDIA_API_KEY": "v-base",
                "NVIDIA_API_KEY_2": "v2",
                "NVIDIA_API_KEY_3": "v3",
            },
        )
        self.assertEqual(
            self.provider(inventory, "nvidia").keys,
            ("NVIDIA_API_KEY", "NVIDIA_API_KEY_2", "NVIDIA_API_KEY_3"),
        )
        self.assertEqual(
            inventory.keys,
            ("NVIDIA_API_KEY", "NVIDIA_API_KEY_2", "NVIDIA_API_KEY_3"),
        )
        self.assertEqual(inventory.slots, 15)
        self.assertEqual(inventory.source, "inventory")

    def test_limits_come_from_config(self) -> None:
        inventory = ki.discover(
            self.providers, {"NVIDIA_API_KEY": "n", "SUBQ_API_KEY": "s"}
        )
        self.assertEqual(self.provider(inventory, "nvidia").slots, 5)
        self.assertEqual(self.provider(inventory, "subq").slots, 5)
        self.assertEqual(inventory.slots, 10)

    def test_models_section_is_not_a_second_provider(self) -> None:
        # models.snap.key_env не делает decision-клиента отдельным
        # провайдером: inventory считает только providers.<name>.
        inventory = ki.discover(self.providers, {"SUBQ_API_KEY": "s"})
        self.assertEqual(
            [item.name for item in inventory.providers], ["nvidia", "subq"]
        )
        self.assertEqual(self.provider(inventory, "subq").slots, 5)
        self.assertEqual(inventory.slots, 5)

    def test_custom_limit_is_not_hardcoded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = write_config(
                Path(tmp),
                CONFIG_HEAD
                + "  nvidia:\n    secret: NVIDIA_API_KEY\n"
                "    numbered: {from: 1, to: 2}\n    limit: 7\n",
            )
            providers = ki.load_providers(path)
        inventory = ki.discover(
            providers, {"NVIDIA_API_KEY": "a", "NVIDIA_API_KEY_2": "b"}
        )
        self.assertEqual(inventory.slots, 14)

    def test_subq_numbering_starts_at_two(self) -> None:
        inventory = ki.discover(
            self.providers,
            {
                "SUBQ_API_KEY": "s",
                "SUBQ_API_KEY_1": "outside-allowlist",
                "SUBQ_API_KEY_2": "s2",
            },
        )
        self.assertEqual(
            self.provider(inventory, "subq").keys,
            ("SUBQ_API_KEY", "SUBQ_API_KEY_2"),
        )
        self.assertEqual(inventory.slots, 10)

    def test_garbage_and_out_of_range_names_ignored(self) -> None:
        inventory = ki.discover(
            self.providers,
            {
                "NVIDIA_API_KEY_0": "x",
                "NVIDIA_API_KEY_17": "x",
                "NVIDIA_API_KEY_01": "x",
                "NVIDIA_API_KEY_X": "x",
                "nvidia_api_key_2": "x",
            },
        )
        self.assertEqual(inventory.keys, ())
        self.assertEqual(inventory.source, "legacy")

    def test_blank_values_are_not_keys(self) -> None:
        inventory = ki.discover(
            self.providers, {"NVIDIA_API_KEY": "   ", "SUBQ_API_KEY": ""}
        )
        self.assertEqual(inventory.keys, ())
        self.assertEqual(inventory.slots, 1)

    def test_empty_set_keeps_previous_corridor(self) -> None:
        self.assertEqual(ki.discover(self.providers, {}).slots, 1)
        self.assertEqual(
            ki.discover(self.providers, {"HARNESS_KEY_SLOTS": "4"}).slots, 4
        )
        self.assertEqual(
            ki.discover(self.providers, {"HARNESS_KEY_SLOTS": "0"}).slots, 1
        )
        self.assertEqual(
            ki.discover(self.providers, {"HARNESS_KEY_SLOTS": "junk"}).slots, 1
        )
        self.assertEqual(ki.discover(self.providers, {}).source, "legacy")

    def test_missing_key_is_not_replaced_by_another(self) -> None:
        inventory = ki.discover(self.providers, {"SUBQ_API_KEY_2": "s"})
        self.assertEqual(self.provider(inventory, "nvidia").keys, ())
        self.assertEqual(inventory.keys, ("SUBQ_API_KEY_2",))

    def test_no_values_in_report_or_human_output(self) -> None:
        inventory = ki.discover(
            self.providers,
            {"NVIDIA_API_KEY": MARKER + "-nvidia", "SUBQ_API_KEY_2": MARKER + "-subq"},
        )
        text = json.dumps(ki.report(inventory)) + ki.format_human(inventory)
        self.assertNotIn(MARKER, text)
        self.assertIn("NVIDIA_API_KEY", text)
        self.assertIn("SUBQ_API_KEY_2", text)

    def test_cli_json_is_value_free(self) -> None:
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"NVIDIA_API_KEY": MARKER}, clear=False):
            with contextlib.redirect_stdout(out):
                code = ki.main(["--config", str(CANONICAL), "--json"])
        self.assertEqual(code, 0)
        rendered = out.getvalue()
        self.assertNotIn(MARKER, rendered)
        payload = json.loads(rendered)
        self.assertIn("NVIDIA_API_KEY", payload["keys"])
        self.assertEqual(payload["source"], "inventory")
        self.assertGreaterEqual(payload["slots"], 1)

    def test_cli_missing_config_fails_cleanly(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = ki.main(["--config", "/nonexistent/fah.config.yml"])
        self.assertEqual(code, 1)
        self.assertIn("fah.config.yml", err.getvalue())

    # --- A-37 остаток: env-override HARNESS_KEY_LIMIT_<PROVIDER> ---

    def test_env_limit_name_is_uppercase_with_underscores(self) -> None:
        self.assertEqual(ki.limit_env_name("subq"), "HARNESS_KEY_LIMIT_SUBQ")
        self.assertEqual(
            ki.limit_env_name("my-provider"), "HARNESS_KEY_LIMIT_MY_PROVIDER"
        )

    def test_env_limit_overrides_config(self) -> None:
        inventory = ki.discover(
            self.providers,
            {
                "SUBQ_API_KEY": "s",
                "HARNESS_KEY_LIMIT_SUBQ": "2",
                "NVIDIA_API_KEY": "n",
                "HARNESS_KEY_LIMIT_NVIDIA": "7",
            },
        )
        self.assertEqual(self.provider(inventory, "subq").limit, 2)
        self.assertEqual(self.provider(inventory, "subq").slots, 2)
        self.assertEqual(self.provider(inventory, "nvidia").limit, 7)
        self.assertEqual(inventory.slots, 9)

    def test_env_limit_does_not_leak_to_other_providers(self) -> None:
        inventory = ki.discover(
            self.providers,
            {"SUBQ_API_KEY": "s", "NVIDIA_API_KEY": "n", "HARNESS_KEY_LIMIT_SUBQ": "3"},
        )
        self.assertEqual(self.provider(inventory, "subq").limit, 3)
        self.assertEqual(self.provider(inventory, "nvidia").limit, 5)

    def test_no_env_limit_keeps_config_behaviour(self) -> None:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            inventory = ki.discover(
                self.providers, {"SUBQ_API_KEY": "s", "NVIDIA_API_KEY": "n"}
            )
        self.assertEqual(caught, [])
        self.assertEqual(self.provider(inventory, "subq").limit, 5)
        self.assertEqual(self.provider(inventory, "nvidia").limit, 5)
        self.assertEqual(inventory.slots, 10)

    def test_invalid_env_limit_falls_back_to_config_with_warning(self) -> None:
        for provider in ("SUBQ", "NVIDIA"):
            for raw in ("", "   ", "junk", "0", "-3", "2.5", "+4", "0x10"):
                with self.subTest(provider=provider, raw=raw):
                    with self.assertWarns(UserWarning) as ctx:
                        limit = ki.effective_limit(
                            next(
                                item
                                for item in self.providers
                                if item.name == provider.lower()
                            ),
                            {f"HARNESS_KEY_LIMIT_{provider}": raw},
                        )
                    expected = 5 if provider == "SUBQ" else 5
                    self.assertEqual(limit, expected)
                    message = str(ctx.warning)
                    self.assertIn(f"HARNESS_KEY_LIMIT_{provider}", message)
                    self.assertIn(str(expected), message)
                    if raw.strip():
                        self.assertNotIn(raw.strip(), message)

    def test_invalid_env_limit_does_not_crash_discover(self) -> None:
        with self.assertWarns(UserWarning):
            inventory = ki.discover(
                self.providers,
                {"SUBQ_API_KEY": "s", "HARNESS_KEY_LIMIT_SUBQ": "0"},
            )
        self.assertEqual(self.provider(inventory, "subq").limit, 5)
        self.assertEqual(inventory.slots, 5)

    def test_unknown_provider_env_limit_is_ignored(self) -> None:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            inventory = ki.discover(
                self.providers,
                {
                    "SUBQ_API_KEY": "s",
                    "HARNESS_KEY_LIMIT_UNKNOWN": "9",
                    "HARNESS_KEY_LIMIT_SUBQEXTRA": "9",
                },
            )
        self.assertEqual(caught, [])
        self.assertEqual(self.provider(inventory, "subq").limit, 5)
        self.assertEqual([item.name for item in inventory.providers], ["nvidia", "subq"])

    def test_env_limit_value_is_never_printed(self) -> None:
        with self.assertWarns(UserWarning) as ctx:
            inventory = ki.discover(
                self.providers,
                {"SUBQ_API_KEY": "s", "HARNESS_KEY_LIMIT_SUBQ": MARKER},
            )
        text = (
            str(ctx.warning)
            + json.dumps(ki.report(inventory))
            + ki.format_human(inventory)
        )
        self.assertNotIn(MARKER, text)
        self.assertIn("HARNESS_KEY_LIMIT_SUBQ", str(ctx.warning))
        self.assertIn("5", str(ctx.warning))

    def test_cli_json_uses_env_limit(self) -> None:
        # Shipped-конфиг subq больше не объявляет: CLI env-limit путь
        # проверяем на временном конфиге с явной декларацией subq.
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = write_config(
                Path(tmp),
                CONFIG_HEAD
                + "  nvidia:\n    secret: NVIDIA_API_KEY\n"
                "    numbered: {from: 1, to: 16}\n    limit: 5\n"
                + "  subq:\n    secret: SUBQ_API_KEY\n"
                "    numbered: {from: 2, to: 16}\n    limit: 5\n",
            )
            out = io.StringIO()
            with mock.patch.dict(
                os.environ,
                {"SUBQ_API_KEY": "s", "HARNESS_KEY_LIMIT_SUBQ": "4"},
                clear=True,
            ):
                with contextlib.redirect_stdout(out):
                    code = ki.main(["--config", str(cfg_path), "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(out.getvalue())
            subq = next(
                item for item in payload["providers"] if item["name"] == "subq"
            )
            self.assertEqual(subq["limit"], 4)
            self.assertEqual(subq["slots"], 4)


class BoundedConfigReadTest(unittest.TestCase):
    """fah.config.yml читается с лимитом harness_config.MAX_FILE_BYTES."""

    BODY = (
        "version: 1\n"
        "providers:\n"
        "  nvidia:\n"
        "    secret: NVIDIA_API_KEY\n"
        "    numbered: {from: 1, to: 1}\n"
        "    limit: 1\n"
    )

    def test_oversized_config_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = write_config(
                Path(tmp), self.BODY + "#" * ki.MAX_CONFIG_FILE_BYTES + "\n"
            )
            with self.assertRaises(OSError) as ctx:
                ki.load_providers(path)
        self.assertIn("too large", str(ctx.exception))

    def test_at_limit_config_is_identical(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            baseline_path = write_config(Path(tmp), self.BODY)
            baseline = ki.load_providers(baseline_path)
            head = self.BODY + "# "
            pad = ki.MAX_CONFIG_FILE_BYTES - len(head.encode()) - 1
            path_text = head + "x" * pad + "\n"
            self.assertEqual(len(path_text.encode()), ki.MAX_CONFIG_FILE_BYTES)
            at_limit = write_config(Path(tmp), path_text)
            self.assertEqual(ki.load_providers(at_limit), baseline)

    def test_symlink_config_followed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real = write_config(Path(tmp), self.BODY)
            link = Path(tmp) / "link.yml"
            link.symlink_to(real)
            self.assertEqual(
                [p.name for p in ki.load_providers(link)], ["nvidia"]
            )


if __name__ == "__main__":
    unittest.main()
