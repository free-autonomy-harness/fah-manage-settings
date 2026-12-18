"""Тесты harness.yml: strict loader, validator, cross-checks и CLI.

Сеть не используется: G1 (no-network) патчит socket. Тесты повторяют
acceptance-матрицу HARNESS_YML.md v1.1 (§10 PR1): L1-L23, S1-S10, V1-V16,
N1-N11, P1-P6, I1-I3, D1-D4, X1-X2b, E1, C1.
"""
from __future__ import annotations

import codecs
import contextlib
import io
import json
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import harness_config as hc  # noqa: E402

OWNER = "free-autonomy-harness"
CANONICAL = ROOT / "harness.yml"

BASE = (
    'version: "1"\n'
    "repos:\n"
    "  core: {name: fah-core, kind: harness}\n"
    "  work: {name: fah-work, kind: harness}\n"
    "  verify: {name: fah-verify, kind: harness}\n"
    "  manage: {name: fah-manage-settings, kind: harness}\n"
)

DEFAULT_VARIABLES = (
    "variables:\n"
    "  FOO:\n"
    "    value: bar\n"
    "    scope: repo\n"
    "    repos: [core]\n"
)

MANAGE_LINE = "  manage: {name: fah-manage-settings, kind: harness}\n"


def doc(*sections: str, extra_repos: str = "") -> str:
    base = BASE
    if extra_repos:
        base = base.replace(MANAGE_LINE, MANAGE_LINE + extra_repos)
    return base + "".join(sections)


def var_entry(
    name: str = "FOO",
    body: str = "value: bar\nscope: repo\nrepos: [core]",
) -> str:
    indented = "\n".join("    " + line for line in body.splitlines())
    return f"variables:\n  {name}:\n{indented}\n"


def impure_block(body: str) -> str:
    indented = "\n".join("  " + line for line in body.strip("\n").splitlines())
    return f"impure:\n{indented}\n"


def load(text: str | bytes, owner: str = OWNER) -> hc.HarnessConfig:
    data = text.encode("utf-8") if isinstance(text, str) else text
    loaded = hc.load_strict(data)
    return hc.validate_config(
        loaded.data, runtime_owner=owner, marks=loaded.marks
    )


class ConfigErrorMixin(unittest.TestCase):
    def assert_error(
        self,
        text: str | bytes,
        *needles: str,
        owner: str = OWNER,
    ) -> hc.ConfigError:
        with self.assertRaises(hc.ConfigError) as ctx:
            load(text, owner)
        message = str(ctx.exception)
        self.assertIn("harness.yml", message)
        for needle in needles:
            self.assertIn(needle, message)
        return ctx.exception


# ---------------------------------------------------------------------------
# L1-L23: strict loader
# ---------------------------------------------------------------------------


class StrictLoaderTest(ConfigErrorMixin):
    def test_L1_empty_file(self) -> None:
        self.assert_error("", "empty document")
        self.assert_error("   \n\n", "empty document")

    def test_L1b_comments_only(self) -> None:
        with self.assertRaises(hc.ConfigError) as ctx:
            load("# only a comment\n")
        self.assertIn("empty document", str(ctx.exception))

    def test_L2_multi_document(self) -> None:
        self.assert_error(
            'version: "1"\n---\nversion: "1"\n', "multiple YAML documents"
        )

    def test_L3_top_level_not_map(self) -> None:
        self.assert_error("- a\n- b\n", "top-level must be a mapping")
        self.assert_error("hello\n", "top-level must be a mapping")

    def test_L4_anchor(self) -> None:
        self.assert_error("owner: &a acme\n", "anchors are forbidden")

    def test_L5_alias(self) -> None:
        # Документ без anchor: alias не разрешается, но event-проход обязан
        # отвергнуть его сам, не полагаясь на ошибку composer'а.
        self.assert_error("owner: *a\n", "aliases are forbidden")

    def test_L6_merge_key(self) -> None:
        self.assert_error(
            doc(var_entry(body="<<: {value: bar}\nscope: repo\nrepos: [core]")),
            "merge keys are forbidden",
        )

    def test_L7_explicit_tags(self) -> None:
        self.assert_error('version: !!str "1"\n', "explicit tags are forbidden")
        self.assert_error("owner: !x acme\n", "explicit tags are forbidden")
        self.assert_error("!!map {owner: acme}\n", "explicit tags are forbidden")

    def test_L8_duplicate_key_exact(self) -> None:
        self.assert_error('version: "1"\nowner: a\nowner: b\n', "duplicate key")

    def test_L9_duplicate_key_casefold(self) -> None:
        self.assert_error('version: "1"\nOwner: a\nowner: b\n', "duplicate key (casefold)")
        self.assert_error(
            doc("variables:\n  FOO:\n    Value: a\n    value: b\n"),
            "duplicate key (casefold)",
        )

    def test_L10_bool_on(self) -> None:
        self.assert_error(
            doc(var_entry(body="value: on\nscope: repo\nrepos: [core]")),
            "non-string scalar",
        )

    def test_L11_bool_yes(self) -> None:
        self.assert_error(
            doc(var_entry(body="value: yes\nscope: repo\nrepos: [core]")),
            "non-string scalar",
        )

    def test_L12_int_leading_zero(self) -> None:
        self.assert_error(
            doc(var_entry(body="value: 01\nscope: repo\nrepos: [core]")),
            "non-string scalar",
        )

    def test_L13_date(self) -> None:
        self.assert_error(
            doc(var_entry(body="value: 2026-12-15\nscope: repo\nrepos: [core]")),
            "non-string scalar",
        )

    def test_L14_version_int(self) -> None:
        self.assert_error("version: 1\nrepos: {}\n", "non-string scalar")

    def test_L15_null_and_empty(self) -> None:
        self.assert_error(
            doc(var_entry(body="value: null\nscope: repo\nrepos: [core]")),
            "non-string scalar",
        )
        self.assert_error(
            doc(var_entry(body="value:\nscope: repo\nrepos: [core]")),
            "non-string scalar",
        )

    def test_L16_literal_block(self) -> None:
        self.assert_error(
            doc(var_entry(body="value: |\n  bar\nscope: repo\nrepos: [core]")),
            "block scalars are forbidden",
        )

    def test_L17_folded_block(self) -> None:
        self.assert_error(
            doc(var_entry(body="value: >\n  bar\nscope: repo\nrepos: [core]")),
            "block scalars are forbidden",
        )

    def test_L18_plain_multiline(self) -> None:
        self.assert_error(
            doc(var_entry(body="value: bar\n  baz\nscope: repo\nrepos: [core]")),
            "multiline scalars are forbidden",
        )

    def test_L18b_quoted_multiline(self) -> None:
        self.assert_error(
            doc(var_entry(body='value: "bar\n  baz"\nscope: repo\nrepos: [core]')),
            "multiline scalars are forbidden",
        )

    def test_L18c_escaped_newline(self) -> None:
        self.assert_error(
            doc(var_entry(body='value: "bar\\nbaz"\nscope: repo\nrepos: [core]')),
            "multiline scalars are forbidden",
        )

    def test_L19_file_too_large(self) -> None:
        data = b'version: "1"\n' + b"#" * hc.MAX_FILE_BYTES
        self.assert_error(data, "file too large")

    def test_L20_depth(self) -> None:
        self.assert_error(
            "a:\n  b:\n    c:\n      d:\n        e: x\n",
            "nesting depth",
        )

    def test_L21_node_cap(self) -> None:
        items = "".join(f"  - a{i}\n" for i in range(hc.MAX_NODES + 1))
        self.assert_error("version: \"1\"\nx:\n" + items, "too many YAML nodes")

    def test_L22_bom(self) -> None:
        self.assert_error(codecs.BOM_UTF8 + b'version: "1"\n', "BOM")

    def test_L23_invalid_utf8(self) -> None:
        self.assert_error(b'version: "\xff"\n', "invalid UTF-8")

    def test_size_at_limit_ok(self) -> None:
        text = doc(DEFAULT_VARIABLES)
        padding = hc.MAX_FILE_BYTES - len(text.encode("utf-8")) - 3
        data = (text + "# " + "x" * padding + "\n").encode("utf-8")
        self.assertEqual(len(data), hc.MAX_FILE_BYTES)
        load(data)

    def test_non_string_mapping_key(self) -> None:
        self.assert_error("1: x\n", "mapping keys must be strings")

    def test_single_explicit_document_is_ok(self) -> None:
        config = load("---\n" + doc(DEFAULT_VARIABLES) + "...\n")
        self.assertIn("FOO", config.variables)


# ---------------------------------------------------------------------------
# S1-S10: schema
# ---------------------------------------------------------------------------


class SchemaTest(ConfigErrorMixin):
    def test_S1_missing_version(self) -> None:
        self.assert_error(
            BASE.replace('version: "1"\n', "") + DEFAULT_VARIABLES, "version"
        )

    def test_S2_version_2(self) -> None:
        self.assert_error(
            BASE.replace('version: "1"', 'version: "2"') + DEFAULT_VARIABLES,
            'version must be "1"',
        )

    def test_S3_bad_owner(self) -> None:
        self.assert_error(
            "version: \"1\"\nowner: \"bad owner\"\n" + BASE.split("\n", 1)[1] + DEFAULT_VARIABLES,
            "owner",
        )

    def test_S4_missing_repos(self) -> None:
        self.assert_error('version: "1"\n' + DEFAULT_VARIABLES, "missing required key")

    def test_S5_missing_base_alias(self) -> None:
        text = doc(DEFAULT_VARIABLES).replace(
            "  core: {name: fah-core, kind: harness}\n", ""
        )
        self.assert_error(text, "missing required base alias")

    def test_S6_bad_kind(self) -> None:
        self.assert_error(
            doc(DEFAULT_VARIABLES).replace("kind: harness", "kind: database", 1),
            "must be one of harness|console|worker|docs",
        )

    def test_S7_name_with_owner(self) -> None:
        self.assert_error(
            doc(DEFAULT_VARIABLES).replace(
                "name: fah-core", f"name: {OWNER}/fah-core"
            ),
            "bare repo name",
        )

    def test_S8_bad_alias(self) -> None:
        self.assert_error(
            doc(DEFAULT_VARIABLES).replace("  core:", "  Core!:", 1),
            "alias must match",
        )

    def test_S9_alias_casefold_duplicate(self) -> None:
        self.assert_error(
            doc(DEFAULT_VARIABLES, extra_repos="  Core: {name: other, kind: harness}\n"),
            "duplicate key (casefold)",
        )

    def test_S10_repo_name_casefold_duplicate(self) -> None:
        self.assert_error(
            doc(
                DEFAULT_VARIABLES,
                extra_repos="  other: {name: FAH-CORE, kind: harness}\n",
            ),
            "duplicate repo name (casefold)",
        )

    def test_too_many_repos(self) -> None:
        extra = "".join(
            f"  r{i}: {{name: repo-{i}, kind: harness}}\n" for i in range(50)
        )
        self.assert_error(
            doc(DEFAULT_VARIABLES, extra_repos=extra), "1..50"
        )

    def test_repo_entry_must_be_mapping(self) -> None:
        self.assert_error(
            doc(DEFAULT_VARIABLES).replace(
                "  core: {name: fah-core, kind: harness}", "  core: fah-core"
            ),
            "must be a mapping",
        )


# ---------------------------------------------------------------------------
# V1-V16: variables
# ---------------------------------------------------------------------------


class VariablesTest(ConfigErrorMixin):
    def test_V1_unknown_top_level_key(self) -> None:
        self.assert_error(doc(DEFAULT_VARIABLES, "defaults: {}\n"), "unknown key")

    def test_V2_unknown_entry_keys(self) -> None:
        self.assert_error(
            doc(var_entry(body="value: x\nscope: repo\nrepos: [core]\nextra: y")),
            "unknown key",
        )
        self.assert_error(
            doc(DEFAULT_VARIABLES).replace(
                "kind: harness", "kind: harness, extra: x", 1
            ),
            "unknown key",
        )

    def test_V3_value_and_state(self) -> None:
        self.assert_error(
            doc(var_entry(body="value: x\nstate: absent\nrepos: [core]")),
            "exactly one of value/state",
        )

    def test_V4_neither_value_nor_state(self) -> None:
        self.assert_error(
            doc(var_entry(body="scope: repo\nrepos: [core]")),
            "exactly one of value/state",
        )

    def test_V5_state_present(self) -> None:
        self.assert_error(
            doc(var_entry(body="state: present\nrepos: [core]")),
            'state must be "absent"',
        )

    def test_V6_bad_scope(self) -> None:
        self.assert_error(
            doc(var_entry(body="value: x\nscope: global\nrepos: [core]")),
            "scope must be repo or org",
        )

    def test_V7_repo_scope_with_visibility(self) -> None:
        self.assert_error(
            doc(
                var_entry(
                    body="value: x\nscope: repo\nrepos: [core]\nvisibility: all"
                )
            ),
            "only allowed for org scope",
        )

    def test_V8_org_without_visibility(self) -> None:
        self.assert_error(
            doc(var_entry(body="value: x\nscope: org\nrepos: [core]")),
            "visibility is required",
        )

    def test_V9_org_selected_without_selected_repos(self) -> None:
        self.assert_error(
            doc(
                var_entry(
                    body="value: x\nscope: org\nrepos: [core]\nvisibility: selected"
                )
            ),
            "selected_repos is required",
        )

    def test_V10_org_all_with_selected_repos(self) -> None:
        self.assert_error(
            doc(
                var_entry(
                    body=(
                        "value: x\nscope: org\nrepos: [core]\n"
                        "visibility: all\nselected_repos: [core]"
                    )
                )
            ),
            "only allowed with visibility: selected",
        )

    def test_V11_empty_repos(self) -> None:
        self.assert_error(
            doc(var_entry(body="value: x\nscope: repo\nrepos: []")),
            "non-empty list",
        )

    def test_V12_unknown_repo_alias(self) -> None:
        self.assert_error(
            doc(var_entry(body="value: x\nscope: repo\nrepos: [nope]")),
            "unknown alias",
        )

    def test_V13_duplicate_repo_alias(self) -> None:
        self.assert_error(
            doc(var_entry(body="value: x\nscope: repo\nrepos: [core, core]")),
            "duplicate alias",
        )

    def test_V14_repos_not_subset_of_selected(self) -> None:
        self.assert_error(
            doc(
                var_entry(
                    body=(
                        "value: x\nscope: org\nrepos: [core, work]\n"
                        "visibility: selected\nselected_repos: [core]"
                    )
                )
            ),
            "subset",
        )

    def test_V15_visibility_public(self) -> None:
        self.assert_error(
            doc(
                var_entry(
                    body=(
                        "value: x\nscope: org\nrepos: [core]\n"
                        "visibility: public\nselected_repos: [core]"
                    )
                )
            ),
            "visibility must be one of",
        )

    def test_V16_selected_repos_unknown_alias(self) -> None:
        self.assert_error(
            doc(
                var_entry(
                    body=(
                        "value: x\nscope: org\nrepos: [core]\n"
                        "visibility: selected\nselected_repos: [nope]"
                    )
                )
            ),
            "unknown alias",
        )

    def test_V17_absent_forbids_visibility(self) -> None:
        for scope in ("repo", "org"):
            with self.subTest(scope=scope):
                self.assert_error(
                    doc(
                        var_entry(
                            body=(
                                f"state: absent\nscope: {scope}\nrepos: [core]\n"
                                "visibility: all"
                            )
                        )
                    ),
                    "forbidden with state: absent",
                )

    def test_V18_absent_forbids_selected_repos(self) -> None:
        for scope in ("repo", "org"):
            with self.subTest(scope=scope):
                self.assert_error(
                    doc(
                        var_entry(
                            body=(
                                f"state: absent\nscope: {scope}\nrepos: [core]\n"
                                "selected_repos: [core]"
                            )
                        )
                    ),
                    "forbidden with state: absent",
                )

    def test_too_many_variables(self) -> None:
        entries = "".join(
            f"  VAR_{i}:\n    value: x\n    scope: repo\n    repos: [core]\n"
            for i in range(201)
        )
        self.assert_error(doc("variables:\n" + entries), "at most 200")

    def test_variable_entry_must_be_mapping(self) -> None:
        self.assert_error(doc("variables:\n  FOO: bar\n"), "must be a mapping")

    def test_value_must_be_string(self) -> None:
        self.assert_error(
            doc("variables:\n  FOO:\n    value: [a]\n    scope: repo\n    repos: [core]\n"),
            "must be a string",
        )

    def test_valid_org_entry(self) -> None:
        config = load(
            doc(
                var_entry(
                    body=(
                        "value: \"{owner}/x\"\nscope: org\nrepos: [core, work]\n"
                        "visibility: selected\nselected_repos: [core, work]"
                    )
                )
            )
        )
        entry = config.variables["FOO"]
        self.assertEqual(entry.scope, "org")
        self.assertEqual(entry.visibility, "selected")
        self.assertEqual(entry.selected_repos, ("core", "work"))


# ---------------------------------------------------------------------------
# N1-N11: names and values
# ---------------------------------------------------------------------------


class NamesAndValuesTest(ConfigErrorMixin):
    def test_N1_lower_case_name(self) -> None:
        self.assert_error(doc(var_entry(name="lower_case")), "name must match")

    def test_N2_github_prefix(self) -> None:
        self.assert_error(doc(var_entry(name="GITHUB_TOKEN_X")), "GITHUB_ prefix")

    def test_N3_casefold_duplicate(self) -> None:
        self.assert_error(
            doc(
                "variables:\n"
                "  FOO:\n    value: a\n    scope: repo\n    repos: [core]\n"
                "  foo:\n    value: b\n    scope: repo\n    repos: [core]\n"
            ),
            "duplicate key (casefold)",
        )

    def test_N4_secret_like_names(self) -> None:
        for name in (
            "NVIDIA_API_KEY_1",
            "MY_TOKEN_2",
            "DB_PASSWORD",
            "APP_PRIVATE_KEY",
            "REVIEW_API_KEY",
        ):
            with self.subTest(name=name):
                self.assert_error(
                    doc(var_entry(name=name)), "secret-like name"
                )

    def test_N5_api_key_substring(self) -> None:
        self.assert_error(doc(var_entry(name="FOO_API_KEY_BAR")), "secret-like name")

    def test_N6_key_slots_allowed(self) -> None:
        config = load(doc(var_entry(name="HARNESS_KEY_SLOTS", body="value: \"1\"\nscope: repo\nrepos: [work]")))
        self.assertIn("HARNESS_KEY_SLOTS", config.variables)
        # HARNESS_KEY_SLOT (без S) и REVIEW_MODEL тоже не секрет-like.
        load(doc(var_entry(name="HARNESS_KEY_SLOT", body="value: x\nscope: repo\nrepos: [core]")))
        load(doc(var_entry(name="REVIEW_MODEL", body="value: x\nscope: repo\nrepos: [core]")))

    def test_N7_value_too_long(self) -> None:
        self.assert_error(
            doc(var_entry(body=f"value: {'x' * (hc.MAX_VALUE_BYTES + 1)}\nscope: repo\nrepos: [core]")),
            "exceeds",
        )

    def test_N7b_value_at_limit_ok(self) -> None:
        config = load(
            doc(var_entry(body=f"value: {'x' * hc.MAX_VALUE_BYTES}\nscope: repo\nrepos: [core]"))
        )
        self.assertEqual(len(config.variables["FOO"].resolved_value or ""), hc.MAX_VALUE_BYTES)

    def test_N8_actions_expression(self) -> None:
        self.assert_error(
            doc(var_entry(body='value: "${{ vars.X }}"\nscope: repo\nrepos: [core]')),
            "Actions expression",
        )

    def test_N9_control_characters(self) -> None:
        self.assert_error(
            doc(var_entry(body='value: "a\\tb"\nscope: repo\nrepos: [core]')),
            "printable",
        )
        self.assert_error(
            doc(var_entry(body='value: "a\\x01b"\nscope: repo\nrepos: [core]')),
            "printable",
        )

    def test_N10_literal_owner(self) -> None:
        self.assert_error(
            doc(var_entry(body=f"value: {OWNER}/fah-core\nscope: repo\nrepos: [core]")),
            "use {owner}",
        )

    def test_N10b_literal_owner_case_insensitive(self) -> None:
        self.assert_error(
            doc(var_entry(body="value: Free-Autonomy-Harness\nscope: repo\nrepos: [core]")),
            "use {owner}",
        )

    def test_N11_secret_scan(self) -> None:
        self.assert_error(
            doc(var_entry(body="value: AKIAABCDEFGHIJKLMNOP\nscope: repo\nrepos: [core]")),
            "secret-scan",
        )

    def test_name_too_long(self) -> None:
        self.assert_error(doc(var_entry(name="A" * 129)), "max 128")

    def test_name_must_start_upper(self) -> None:
        self.assert_error(doc(var_entry(name="1FOO")), "name must match")


# ---------------------------------------------------------------------------
# P1-P6: placeholders
# ---------------------------------------------------------------------------


class PlaceholderTest(ConfigErrorMixin):
    def test_P1_owner_placeholder(self) -> None:
        config = load(
            doc(var_entry(body="value: \"{owner}/x\"\nscope: repo\nrepos: [core]")),
            owner="acme",
        )
        self.assertEqual(config.variables["FOO"].resolved_value, "acme/x")

    def test_P2_repos_placeholder(self) -> None:
        config = load(
            doc(var_entry(body='value: "{repos.core}"\nscope: repo\nrepos: [core]'))
        )
        self.assertEqual(config.variables["FOO"].resolved_value, "fah-core")

    def test_P3_unknown_placeholder(self) -> None:
        self.assert_error(
            doc(var_entry(body='value: "{foo}"\nscope: repo\nrepos: [core]')),
            "stray brace",
        )

    def test_P4_unknown_repo_placeholder(self) -> None:
        self.assert_error(
            doc(var_entry(body='value: "{repos.nope}"\nscope: repo\nrepos: [core]')),
            "unknown alias",
        )

    def test_P5_literal_braces(self) -> None:
        for value in ("{", "}", "a{b}", "x { owner }"):
            with self.subTest(value=value):
                self.assert_error(
                    doc(var_entry(body=f'value: "{value}"\nscope: repo\nrepos: [core]')),
                    "stray brace",
                )

    def test_P6_placeholder_in_name_alias_state(self) -> None:
        quoted_name_doc = doc(DEFAULT_VARIABLES).replace("  FOO:", '  "{OWNER}":')
        self.assert_error(quoted_name_doc, "name must match")
        quoted_alias_doc = doc(DEFAULT_VARIABLES).replace(
            "  core: {name: fah-core, kind: harness}",
            '  core: {name: fah-core, kind: harness}\n  "{owner}": {name: other, kind: harness}',
        )
        self.assert_error(quoted_alias_doc, "alias must match")
        self.assert_error(
            doc(var_entry(body="scope: repo\nrepos: [core]\nstate: ignored")),
            'state must be "absent"',
        )
        self.assert_error(
            doc(var_entry(body='scope: repo\nrepos: [core]\nstate: "{owner}"')),
            'state must be "absent"',
        )
        self.assert_error(
            doc(var_entry(body="value: x\nscope: \"{owner}\"\nrepos: [core]")),
            "scope must be",
        )


# ---------------------------------------------------------------------------
# I1-I3, D1-D4: impure and runtime denylist
# ---------------------------------------------------------------------------


class ImpureAndDenylistTest(ConfigErrorMixin):
    def test_I1_secrets_overlap_variables(self) -> None:
        self.assert_error(
            doc(DEFAULT_VARIABLES, impure_block("secrets: [FOO]")),
            "duplicate name (casefold)",
        )

    def test_I2_secrets_overlap_runtime_variables(self) -> None:
        self.assert_error(
            doc(DEFAULT_VARIABLES, impure_block("secrets: [BAR]\nruntime_variables: [BAR]")),
            "duplicate name (casefold)",
        )

    def test_I5_github_prefix_in_impure(self) -> None:
        self.assert_error(
            doc(DEFAULT_VARIABLES, impure_block("secrets: [GITHUB_FOO]")),
            "GITHUB_ prefix",
        )
        self.assert_error(
            doc(DEFAULT_VARIABLES, impure_block("runtime_variables: [GITHUB_FOO]")),
            "GITHUB_ prefix",
        )

    def test_I3_unknown_impure_key(self) -> None:
        self.assert_error(
            doc(DEFAULT_VARIABLES, impure_block("secrets_values: [X]")),
            "unknown key",
        )

    def test_D1_each_runtime_name_rejected(self) -> None:
        for name in sorted(hc.RUNTIME_DENYLIST):
            with self.subTest(name=name):
                self.assert_error(
                    doc(var_entry(name=name)),
                    "runtime-owned name",
                )
                self.assert_error(
                    doc(DEFAULT_VARIABLES, impure_block(f"runtime_variables: [{name}]")),
                    "runtime-owned name",
                )

    def test_D1b_runtime_name_in_secrets_rejected(self) -> None:
        self.assert_error(
            doc(DEFAULT_VARIABLES, impure_block("secrets: [HARNESS_PAUSED]")),
            "runtime-owned name",
        )

    def test_D1c_absent_on_runtime_rejected(self) -> None:
        self.assert_error(
            doc(var_entry(name="HARNESS_PAUSED", body="state: absent\nrepos: [core]")),
            "runtime-owned name",
        )

    def test_D2_target_prefix(self) -> None:
        self.assert_error(
            doc(var_entry(name="HARNESS_TARGET_FAH_DOCS")), "runtime-owned name"
        )
        self.assert_error(
            doc(DEFAULT_VARIABLES, impure_block("runtime_variables: [HARNESS_TARGET_FAH_DOCS]")),
            "runtime-owned name",
        )

    def test_D3_similar_name_allowed(self) -> None:
        config = load(doc(var_entry(name="HARNESS_PAUSED_OLD")))
        self.assertIn("HARNESS_PAUSED_OLD", config.variables)

    def test_D4_exact_names_in_impure(self) -> None:
        for name in ("HARNESS_TARGET", "HARNESS_COMMENT_WATERMARK"):
            with self.subTest(name=name):
                self.assert_error(
                    doc(DEFAULT_VARIABLES, impure_block(f"runtime_variables: [{name}]")),
                    "runtime-owned name",
                )

    def test_key_slots_not_in_impure(self) -> None:
        self.assert_error(
            doc(DEFAULT_VARIABLES, impure_block("runtime_variables: [HARNESS_KEY_SLOTS]")),
            "belongs to variables",
        )

    def test_impure_list_limits(self) -> None:
        items = ", ".join(f"S{i}" for i in range(201))
        self.assert_error(
            doc(DEFAULT_VARIABLES, impure_block(f"secrets: [{items}]")),
            "at most 200",
        )

    def test_impure_name_format(self) -> None:
        self.assert_error(
            doc(DEFAULT_VARIABLES, impure_block("secrets: [lower_case]")),
            "name must match",
        )

    def test_manual_actions_limits_and_scan(self) -> None:
        too_long = 'manual_actions: ["' + "x" * 201 + '"]'
        self.assert_error(
            doc(DEFAULT_VARIABLES, impure_block(too_long)),
            "at most 200",
        )
        self.assert_error(
            doc(DEFAULT_VARIABLES, impure_block('manual_actions: ["rotate", "rotate"]')),
            "duplicate manual action",
        )
        self.assert_error(
            doc(
                DEFAULT_VARIABLES,
                impure_block('manual_actions: ["key AKIAABCDEFGHIJKLMNOP here"]'),
            ),
            "secret-scan",
        )


# ---------------------------------------------------------------------------
# X1-X2b: cross-checks
# ---------------------------------------------------------------------------


SETTINGS = {
    "version": 1,
    "owner": OWNER,
    "task_repo": f"{OWNER}/fah-core",
    "repositories": [{"repo": f"{OWNER}/fah-work"}],
    "targets": {"core": f"{OWNER}/fah-core"},
}


class CrossCheckTest(ConfigErrorMixin):
    def _config(self, extra_repos: str = "") -> hc.HarnessConfig:
        return load(doc(DEFAULT_VARIABLES, extra_repos=extra_repos))

    def _targets(self, entries: dict[str, str]) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "targets").mkdir()
        for alias, repo in entries.items():
            (root / "targets" / f"{alias}.yml").write_text(
                f"alias: {alias}\nrepo: {repo}\n", encoding="utf-8"
            )
        return root

    def test_X1_owner_mismatch_settings(self) -> None:
        settings = dict(SETTINGS, owner="other-owner")
        with self.assertRaises(hc.ConfigError) as ctx:
            hc.check_settings(self._config(), settings)
        self.assertIn("settings.yml owner", str(ctx.exception))

    def test_X1b_owner_match_settings(self) -> None:
        check = hc.check_settings(self._config(), SETTINGS)
        self.assertEqual(check.status, "OK")

    def test_X1c_runtime_owner_mismatch_settings(self) -> None:
        config = load(doc(DEFAULT_VARIABLES), owner="acme")
        with self.assertRaises(hc.ConfigError):
            hc.check_settings(config, SETTINGS)

    def test_X1d_task_repo_not_in_registry(self) -> None:
        settings = dict(SETTINGS, task_repo=f"{OWNER}/unknown-repo")
        with self.assertRaises(hc.ConfigError) as ctx:
            hc.check_settings(self._config(), settings)
        self.assertIn("task_repo", str(ctx.exception))

    def test_X2_non_infra_target_in_repos(self) -> None:
        core = self._targets(
            {"fain": f"{OWNER}/fain", "core": f"{OWNER}/fah-core"}
        )
        config = self._config(extra_repos="  fain: {name: fain, kind: harness}\n")
        with self.assertRaises(hc.ConfigError) as ctx:
            hc.check_core_targets(config, hc.read_core_targets(core), source=str(core))
        self.assertIn("non-infra target", str(ctx.exception))

    def test_X2b_infra_target_in_repos_ok(self) -> None:
        core = self._targets({"core": f"{OWNER}/fah-core"})
        check = hc.check_core_targets(
            self._config(), hc.read_core_targets(core), source=str(core)
        )
        self.assertEqual(check.status, "OK")

    def test_X3_core_targets_skip(self) -> None:
        check = hc.check_core_targets(self._config(), None, source="no core")
        self.assertEqual(check.status, "SKIP")
        self.assertIn("core targets unavailable", check.message)

    def test_app_manifest_owner(self) -> None:
        manifest = {"installation": {"owner": OWNER}}
        self.assertEqual(
            hc.check_app_manifest(self._config(), manifest).status, "OK"
        )
        with self.assertRaises(hc.ConfigError):
            hc.check_app_manifest(self._config(), {"installation": {"owner": "acme"}})

    def test_load_and_validate_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            core = self._targets({"core": f"{OWNER}/fah-core"})
            settings = root / "settings.yml"
            settings.write_text(
                yaml.safe_dump(SETTINGS, sort_keys=False), encoding="utf-8"
            )
            manifest = root / "app-manifest.yml"
            manifest.write_text(
                yaml.safe_dump({"installation": {"owner": OWNER}}), encoding="utf-8"
            )
            harness = root / "harness.yml"
            harness.write_text(doc(DEFAULT_VARIABLES), encoding="utf-8")
            config, checks = hc.load_and_validate(
                harness,
                runtime_owner=OWNER,
                settings_path=settings,
                app_manifest_path=manifest,
                core_dir=core,
            )
            self.assertEqual(config.resolved_owner, OWNER)
            self.assertTrue(all(check.status == "OK" for check in checks))

    def test_load_and_validate_skip_without_core(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            harness = Path(tmp) / "harness.yml"
            harness.write_text(doc(DEFAULT_VARIABLES), encoding="utf-8")
            _, checks = hc.load_and_validate(harness, runtime_owner=OWNER)
            statuses = [check.status for check in checks]
            self.assertEqual(statuses.count("SKIP"), 3)
            with self.assertRaises(hc.ConfigError) as ctx:
                hc.load_and_validate(harness, runtime_owner=OWNER, strict=True)
            self.assertIn("strict mode", str(ctx.exception))

    def test_load_and_validate_invalid_settings_yaml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            harness = root / "harness.yml"
            harness.write_text(doc(DEFAULT_VARIABLES), encoding="utf-8")
            settings = root / "settings.yml"
            settings.write_text("owner: [unclosed\n", encoding="utf-8")
            with self.assertRaises(hc.ConfigError) as ctx:
                hc.load_and_validate(
                    harness, runtime_owner=OWNER, settings_path=settings
                )
            self.assertIn("invalid YAML", str(ctx.exception))

    def test_load_and_validate_invalid_app_manifest_yaml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            harness = root / "harness.yml"
            harness.write_text(doc(DEFAULT_VARIABLES), encoding="utf-8")
            manifest = root / "app-manifest.yml"
            manifest.write_text("installation: {owner: [unclosed\n", encoding="utf-8")
            with self.assertRaises(hc.ConfigError) as ctx:
                hc.load_and_validate(
                    harness, runtime_owner=OWNER, app_manifest_path=manifest
                )
            self.assertIn("invalid YAML", str(ctx.exception))


# ---------------------------------------------------------------------------
# E1: значения не попадают в ошибки
# ---------------------------------------------------------------------------


class ErrorHygieneTest(ConfigErrorMixin):
    def test_E1_long_value_not_in_error(self) -> None:
        marker = "LEAKMARK"
        value = marker * 7000  # > 48 KiB
        exc = self.assert_error(
            doc(var_entry(body=f"value: {value}\nscope: repo\nrepos: [core]")),
            "exceeds",
        )
        self.assertNotIn(marker, str(exc))

    def test_E1_secret_value_not_in_error(self) -> None:
        token = "AKIAABCDEFGHIJKLMNOP"
        exc = self.assert_error(
            doc(var_entry(body=f"value: {token}\nscope: repo\nrepos: [core]")),
            "secret-scan",
        )
        self.assertNotIn(token, str(exc))

    def test_E1_control_value_not_in_error(self) -> None:
        exc = self.assert_error(
            doc(var_entry(body='value: "LEAKMARK\\x01"\nscope: repo\nrepos: [core]')),
            "printable",
        )
        self.assertNotIn("LEAKMARK", str(exc))

    def test_E1_manual_action_secret_not_in_error(self) -> None:
        token = "AKIAABCDEFGHIJKLMNOP"
        exc = self.assert_error(
            doc(
                DEFAULT_VARIABLES,
                impure_block(f'manual_actions: ["rotate {token} now"]'),
            ),
            "secret-scan",
        )
        self.assertNotIn(token, str(exc))

    def test_error_has_yaml_path_and_mark(self) -> None:
        exc = self.assert_error(
            doc(DEFAULT_VARIABLES).replace("kind: harness", "kind: database", 1),
            "repos.core.kind",
        )
        self.assertRegex(str(exc), r"harness\.yml:\d+:\d+:")


# ---------------------------------------------------------------------------
# C1: canonical file
# ---------------------------------------------------------------------------


class CanonicalFileTest(unittest.TestCase):
    def _config(self, owner: str) -> hc.HarnessConfig:
        loaded = hc.load_strict(CANONICAL.read_bytes())
        return hc.validate_config(
            loaded.data, runtime_owner=owner, marks=loaded.marks
        )

    def test_C1_canonical_valid_for_upstream_and_fork(self) -> None:
        for owner in (OWNER, "acme"):
            with self.subTest(owner=owner):
                config = self._config(owner)
                self.assertEqual(config.resolved_owner, owner)
                self.assertIsNone(config.owner)
                self.assertTrue(config.repos)
                for alias in hc.BASE_ALIASES:
                    self.assertIn(alias, config.repos)
                for entry in config.variables.values():
                    self.assertIsNotNone(entry.resolved_value)
                    if "{owner}" in (entry.value or ""):
                        self.assertTrue(
                            (entry.resolved_value or "").startswith(owner + "/")
                        )
                for name in config.variables:
                    self.assertFalse(hc._is_runtime_name(name))
                    self.assertFalse(name.startswith("GITHUB_"))

    def test_C1b_canonical_matches_repo_metadata(self) -> None:
        config = self._config(OWNER)
        settings = yaml.safe_load((ROOT / "settings.yml").read_text(encoding="utf-8"))
        manifest = yaml.safe_load(
            (ROOT / "bootstrap" / "app-manifest.yml").read_text(encoding="utf-8")
        )
        self.assertEqual(hc.check_settings(config, settings).status, "OK")
        self.assertEqual(hc.check_app_manifest(config, manifest).status, "OK")

    def test_C1c_canonical_repos_are_infra(self) -> None:
        config = self._config(OWNER)
        for entry in config.repos.values():
            self.assertIn(entry.name, hc.INFRA_REPOS, entry.name)

    def test_C1d_canonical_declares_no_runtime_or_secret_names(self) -> None:
        config = self._config(OWNER)
        for name in list(config.variables) + list(config.impure.secrets) + list(
            config.impure.runtime_variables
        ):
            self.assertFalse(hc._is_runtime_name(name), name)

    def test_C1e_no_org_entries_until_org_right_confirmed(self) -> None:
        config = self._config(OWNER)
        for entry in config.variables.values():
            self.assertEqual(entry.scope, "repo", entry.name)

    def test_C1f_key_slots_is_a_managed_variable(self) -> None:
        # fah-core#329 ещё не смержена: dispatch читает vars.HARNESS_KEY_SLOTS,
        # поэтому canonical harness.yml держит переменную управляемой.
        config = self._config(OWNER)
        entry = config.variables["HARNESS_KEY_SLOTS"]
        self.assertEqual((entry.value, entry.resolved_value), ("1", "1"))
        self.assertEqual((entry.scope, entry.repos), ("repo", ("work",)))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


SPEC_EXAMPLE = '''\
version: "1"
owner: free-autonomy-harness

repos:
  core:       {name: fah-core, kind: harness}
  work:       {name: fah-work, kind: harness}
  verify:     {name: fah-verify, kind: harness}
  manage:     {name: fah-manage-settings, kind: harness}
  connection: {name: fah-connection, kind: harness}
  console:    {name: fah-console, kind: console}
  docs:       {name: fah-docs, kind: docs}
  shell:      {name: fah-shell, kind: harness}
  oauth:      {name: oauth-worker-tool, kind: worker}

variables:
  HARNESS_OPERATOR:
    value: beassaf01
    scope: repo
    repos: [manage]

  HARNESS_VERIFY_REPO:
    value: "{repos.verify}"
    scope: repo
    repos: [core, work]

  HARNESS_KEY_SLOTS:
    value: "1"
    scope: repo
    repos: [work]

  LEGACY_FLAG:
    state: absent
    scope: repo
    repos: [core]

  ORG_SAMPLE:
    value: "{owner}"
    scope: org
    repos: [core, work]
    visibility: selected
    selected_repos: [core, work]

impure:
  secrets:
    - NVIDIA_API_KEY_1
  runtime_variables:
    - HERMES_DISABLED_ROUTES
  manual_actions:
    - "owner deploys oauth-worker-tool (wrangler deploy)"
'''


class SpecExampleTest(unittest.TestCase):
    def test_C1_spec_example_is_valid(self) -> None:
        config = load(SPEC_EXAMPLE)
        self.assertEqual(config.resolved_owner, OWNER)
        self.assertEqual(config.variables["ORG_SAMPLE"].visibility, "selected")
        self.assertEqual(config.variables["ORG_SAMPLE"].selected_repos, ("core", "work"))
        self.assertEqual(config.variables["LEGACY_FLAG"].state, "absent")
        self.assertEqual(config.impure.runtime_variables, ("HERMES_DISABLED_ROUTES",))


class CliTest(unittest.TestCase):
    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = hc.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_cli_ok_upstream_and_fork(self) -> None:
        for owner in (OWNER, "acme"):
            with self.subTest(owner=owner):
                code, out, err = self.run_cli(
                    str(CANONICAL), "--owner", owner
                )
                self.assertEqual(code, 0, err)
                self.assertIn(f"owner={owner}", out)

    def test_cli_json_is_value_free(self) -> None:
        code, out, _ = self.run_cli(
            str(CANONICAL), "--owner", OWNER, "--json"
        )
        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertTrue(report["ok"])
        self.assertNotIn(f"{OWNER}/fah-core", out)
        self.assertNotIn("{repos.core}", out)
        self.assertNotIn("{owner}", out)
        self.assertEqual(report["errors"], [])

    def test_cli_invalid_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.yml"
            bad.write_text("version: 1\n", encoding="utf-8")
            code, _, err = self.run_cli(str(bad), "--owner", OWNER)
            self.assertEqual(code, 1)
            self.assertIn("non-string scalar", err)
            code, out, _ = self.run_cli(str(bad), "--owner", OWNER, "--json")
            self.assertEqual(code, 1)
            payload = json.loads(out)
            self.assertFalse(payload["ok"])
            self.assertTrue(payload["errors"])

    def test_cli_strict_without_inputs_fails(self) -> None:
        code, _, err = self.run_cli(
            str(CANONICAL), "--owner", OWNER, "--strict"
        )
        self.assertEqual(code, 1)
        self.assertIn("strict mode", err)

    def test_cli_with_settings_and_manifest(self) -> None:
        code, out, err = self.run_cli(
            str(CANONICAL),
            "--owner",
            OWNER,
            "--settings",
            str(ROOT / "settings.yml"),
            "--app-manifest",
            str(ROOT / "bootstrap" / "app-manifest.yml"),
        )
        self.assertEqual(code, 0, err)
        self.assertIn("settings.yml", out)
        self.assertIn("app manifest", out)

    def test_cli_core_repo_is_network_free_skip(self) -> None:
        code, out, _ = self.run_cli(
            str(CANONICAL),
            "--owner",
            OWNER,
            "--core-repo",
            f"{OWNER}/fah-core",
            "--json",
        )
        self.assertEqual(code, 0)
        report = json.loads(out)
        core = [c for c in report["checks"] if "core targets" in c["message"]]
        self.assertEqual(len(core), 1)
        self.assertEqual(core[0]["status"], "SKIP")

    def test_cli_missing_file(self) -> None:
        code, _, err = self.run_cli("/nonexistent/harness.yml", "--owner", OWNER)
        self.assertEqual(code, 1)
        self.assertIn("No such file", err)


# ---------------------------------------------------------------------------
# G1: no network для всего модуля (setUpModule/tearDownModule)
# ---------------------------------------------------------------------------


_GUARD_PATCHERS: list[object] = []


def _no_network(*args: object, **kwargs: object) -> None:
    raise AssertionError("network access is forbidden in harness.yml tests")


def setUpModule() -> None:
    for attribute in ("socket", "create_connection", "getaddrinfo"):
        patcher = mock.patch.object(socket, attribute, _no_network)
        patcher.start()
        _GUARD_PATCHERS.append(patcher)


def tearDownModule() -> None:
    while _GUARD_PATCHERS:
        _GUARD_PATCHERS.pop().stop()


class NoNetworkTest(unittest.TestCase):
    def test_G1_guard_is_module_wide(self) -> None:
        with self.assertRaises(AssertionError):
            socket.socket()
        with self.assertRaises(AssertionError):
            socket.getaddrinfo("example.com", 443)


if __name__ == "__main__":
    unittest.main()
