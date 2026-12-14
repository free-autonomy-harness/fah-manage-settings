"""Юнит-тесты проверки прав Admin App — без сети."""
from __future__ import annotations

import base64
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import app_permissions as ap  # noqa: E402
from gh import GitHubError  # noqa: E402


class FakeGH:
    """GitHub-клиент-двойка с ответами по path и записью всех вызовов."""

    def __init__(self, responses=None, default=None, token=None) -> None:
        self.responses = responses or {}
        self.default = default if default is not None else {}
        self.token = token
        self.calls: list[tuple] = []
        self.posts: list[tuple[str, dict]] = []

    def _response(self, path):
        response = self.responses.get(path, self.default)
        if isinstance(response, Exception):
            raise response
        return response

    def get(self, path):
        self.calls.append(("get", path, None))
        return self._response(path)

    def post(self, path, data):
        self.calls.append(("post", path, data))
        self.posts.append((path, data))
        return self._response(path)


def make_report(**changes):
    report = {
        "app": "test-app",
        "installation": {
            "id": 1,
            "account": "acme",
            "repositories_covered": 1,
        },
        "required": {"contents": "write"},
        "granted": {"contents": "write"},
        "missing": {},
        "insufficient": {},
        "probe": {},
        "ok": True,
    }
    report.update(changes)
    return report


class CompareTest(unittest.TestCase):
    def test_all_required_permissions_granted(self) -> None:
        result = ap.compare(
            {"contents": "write", "metadata": "read"},
            {"contents": "write", "metadata": "admin"},
        )
        self.assertIs(result["ok"], True)
        self.assertEqual(result["missing"], {})
        self.assertEqual(result["insufficient"], {})

    def test_absent_permission_is_missing(self) -> None:
        result = ap.compare(
            {"contents": "write", "issues": "read"},
            {"contents": "write"},
        )
        self.assertIs(result["ok"], False)
        self.assertEqual(result["missing"], {"issues": "read"})

    def test_read_instead_of_write_is_insufficient(self) -> None:
        result = ap.compare({"contents": "write"}, {"contents": "read"})
        self.assertIs(result["ok"], False)
        self.assertEqual(
            result["insufficient"], {"contents": "write (есть read)"}
        )
        self.assertEqual(result["missing"], {})

    def test_extra_granted_permissions_do_not_break_ok(self) -> None:
        result = ap.compare(
            {"contents": "read"},
            {"contents": "read", "issues": "write", "pages": "write"},
        )
        self.assertIs(result["ok"], True)
        self.assertIn("pages", result["granted"])


class ManifestTest(unittest.TestCase):
    def test_required_permissions_missing_or_empty_is_error(self) -> None:
        for manifest in ({}, {"required_permissions": {}}, {"required_permissions": None}):
            with self.subTest(manifest=manifest):
                with self.assertRaises(ap.PermissionsError):
                    ap.required_permissions(manifest)

    def test_required_permissions_returns_dict(self) -> None:
        required = ap.required_permissions({
            "required_permissions": {"contents": "write", "metadata": "read"}
        })
        self.assertEqual(required, {"contents": "write", "metadata": "read"})

    def test_load_manifest_nonexistent_path_is_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "does-not-exist.yml"
            with self.assertRaises(ap.PermissionsError):
                ap.load_manifest(missing)


class ValidateCoordinatesTest(unittest.TestCase):
    """--repo/--org/--post-to валидируются до любых API-запросов."""

    def test_valid_repo_accepted(self) -> None:
        self.assertEqual(
            ap.validate_repo("free-autonomy-harness/fain"),
            "free-autonomy-harness/fain",
        )

    def test_invalid_repo_rejected(self) -> None:
        for value in (
            "",
            "no-slash",
            "a/b/c",
            "/repo",
            "owner/",
            "own er/repo",
            "owner/re po",
            "owner/.",
            "owner/..",
        ):
            with self.subTest(value=value):
                with self.assertRaises(ap.PermissionsError):
                    ap.validate_repo(value)

    def test_org_validation(self) -> None:
        self.assertEqual(
            ap.validate_owner("free-autonomy-harness", "--org"),
            "free-autonomy-harness",
        )
        for value in ("", "a/b", "a b", "-org", "org-", "org.name"):
            with self.subTest(value=value):
                with self.assertRaises(ap.PermissionsError):
                    ap.validate_owner(value, "--org")

    def test_post_to_validation(self) -> None:
        self.assertEqual(
            ap.parse_post_to("acme/diary#15"), ("acme/diary", 15)
        )
        for value in (
            "",
            "acme/diary",
            "acme/diary#",
            "acme/diary#x",
            "acme/diary#0",
            "acme#1",
            "a/b/c#1",
        ):
            with self.subTest(value=value):
                with self.assertRaises(ap.PermissionsError):
                    ap.parse_post_to(value)


class ProbeRepoTest(unittest.TestCase):
    def test_all_successful_probes_have_no_denied(self) -> None:
        result = ap.probe_repo(FakeGH(default={}), "acme/repo")
        self.assertEqual(result["denied"], [])
        self.assertEqual(result["hints"], {})
        self.assertEqual(
            result["statuses"], {"repo": 200, "issues": 200, "variables": 200}
        )

    def test_variables_forbidden_adds_denied_and_hint(self) -> None:
        path = "/repos/acme/repo/actions/variables"
        gh = FakeGH(
            responses={path: GitHubError(403, "Forbidden", path)},
            default={},
        )
        result = ap.probe_repo(gh, "acme/repo")
        self.assertIn("variables", result["denied"])
        self.assertEqual(result["statuses"]["variables"], 403)
        self.assertIn("Variables", result["hints"]["variables"])


class AppJWTTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.private_pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        cls.public_pem = key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )

    def test_app_installations_signs_base64_pem_with_rs256(self) -> None:
        import jwt

        captured = {}

        class FakeAppGH:
            def __init__(self, token) -> None:
                captured["token"] = token

            def get(self, path):
                captured["path"] = path
                return [{"id": 7}]

        encoded_pem = base64.b64encode(self.private_pem).decode("ascii")
        now = 1_700_000_000
        with mock.patch.object(ap.time, "time", return_value=now):
            result = ap.app_installations(
                "123", encoded_pem, api=FakeAppGH
            )
        self.assertEqual(result, [{"id": 7}])
        self.assertEqual(
            captured["path"], "/app/installations?per_page=100&page=1"
        )
        header = jwt.get_unverified_header(captured["token"])
        self.assertEqual(header["alg"], "RS256")
        self.assertEqual(header["typ"], "JWT")
        payload = jwt.decode(
            captured["token"],
            self.public_pem,
            algorithms=["RS256"],
            options={"verify_exp": False, "verify_iat": False},
        )
        self.assertEqual(
            payload,
            {"iat": now - 60, "exp": now + 540, "iss": "123"},
        )

    def test_manual_rs256_fallback_without_pyjwt(self) -> None:
        import jwt

        with mock.patch.dict(sys.modules, {"jwt": None}):
            token = ap._app_jwt("123", self.private_pem.decode("utf-8"))
        payload = jwt.decode(
            token,
            self.public_pem,
            algorithms=["RS256"],
            options={"verify_exp": False, "verify_iat": False},
        )
        self.assertEqual(payload["iss"], "123")
        self.assertEqual(jwt.get_unverified_header(token)["alg"], "RS256")

    def test_app_installations_follows_all_pages(self) -> None:
        pages = {
            "/app/installations?per_page=100&page=1": [
                {"id": i} for i in range(100)
            ],
            "/app/installations?per_page=100&page=2": [{"id": 100}],
        }

        class PagedGH:
            def __init__(self, token) -> None:
                self.token = token

            def get(self, path):
                return pages[path]

        with mock.patch.object(
            ap, "_app_jwt", return_value="jwt"
        ):
            result = ap.app_installations("123", "unused", api=PagedGH)
        self.assertEqual(len(result), 101)
        self.assertEqual(result[-1], {"id": 100})

    def test_jwt_source_returns_permissions_for_selected_org(self) -> None:
        installations = [
            {
                "id": 1,
                "target_type": "Organization",
                "account": {"login": "other"},
                "permissions": {"contents": "read"},
            },
            {
                "id": 2,
                "target_type": "Organization",
                "account": {"login": "acme"},
                "repository_selection": "all",
                "permissions": {"contents": "write"},
            },
        ]
        with mock.patch.object(
            ap, "app_installations", return_value=installations
        ) as request:
            result = ap.installation_permissions(
                FakeGH(), org="acme", app_id="123", private_key="unused"
            )
        request.assert_called_once_with("123", "unused")
        self.assertEqual(result["source"], "app-jwt")
        self.assertEqual(result["id"], 2)
        self.assertEqual(result["permissions"], {"contents": "write"})
        self.assertEqual(result["repository_selection"], "all")

    def test_org_not_found_returns_unavailable(self) -> None:
        installations = [
            {"id": 1, "account": {"login": "other"}, "permissions": {}}
        ]
        with mock.patch.object(ap, "app_installations", return_value=installations):
            result = ap.installation_permissions(
                FakeGH(), org="acme", app_id="123", private_key="unused"
            )
        self.assertIsNone(result["permissions"])
        self.assertEqual(result["source"], "unavailable")
        self.assertIn("acme", result["reason"])

    def test_jwt_error_returns_unavailable(self) -> None:
        with mock.patch.object(
            ap, "app_installations", side_effect=RuntimeError("bad JWT")
        ):
            result = ap.installation_permissions(
                FakeGH(), org="acme", app_id="123", private_key="unused"
            )
        self.assertIsNone(result["permissions"])
        self.assertEqual(result["source"], "unavailable")
        self.assertIn("bad JWT", result["reason"])


class BuildReportTest(unittest.TestCase):
    manifest = {
        "name": "test-app",
        "required_permissions": {"contents": "write", "issues": "write"},
    }

    def test_variables_probe_failure_marks_report_not_ok(self) -> None:
        variables_path = "/repos/acme/repo/actions/variables"
        gh = FakeGH(
            responses={
                "/installation": {
                    "id": 1,
                    "account": {"login": "acme"},
                    "repository_selection": "all",
                    # variables намеренно нет даже в granted.
                    "permissions": {"contents": "write", "issues": "write"},
                },
                variables_path: GitHubError(403, "Forbidden", variables_path),
            },
            default={},
        )
        with mock.patch.object(
            ap, "app_installations", return_value=[gh.responses["/installation"]]
        ):
            report = ap.build_report(
                gh,
                self.manifest,
                repo="acme/repo",
                app_id="123",
                private_key="unused",
                org="acme",
            )
        self.assertIs(report["ok"], False)
        self.assertIn("variables", report["missing"])
        self.assertEqual(report["missing"]["variables"], "write")

    def test_all_required_permissions_granted_is_ok(self) -> None:
        gh = FakeGH(
            responses={
                "/installation": {
                    "id": 1,
                    "account": {"login": "acme"},
                    "repository_selection": "all",
                    "permissions": {"contents": "write", "issues": "write"},
                },
                "/installation/repositories?per_page=1": {"total_count": 2},
            },
            default={},
        )
        with mock.patch.object(
            ap, "app_installations", return_value=[gh.responses["/installation"]]
        ):
            report = ap.build_report(
                gh,
                self.manifest,
                repo="acme/repo",
                app_id="123",
                private_key="unused",
                org="acme",
            )
        self.assertIs(report["ok"], True)
        self.assertEqual(report["missing"], {})
        self.assertEqual(report["insufficient"], {})

    def test_unknown_granted_is_not_ok_even_with_successful_probes(self) -> None:
        # Неизвестная карта прав = unknown, а не ok: пробы подтверждают лишь
        # три ресурса на одном репо, не всю карту. Exit 1 без --report.
        installation = {
            "permissions": None,
            "source": "unavailable",
            "reason": "JWT unavailable",
        }
        with mock.patch.object(
            ap, "installation_permissions", return_value=installation
        ):
            report = ap.build_report(
                FakeGH(default={}), self.manifest, repo="acme/repo"
            )
        self.assertEqual(report["granted"], {})
        self.assertEqual(report["granted_source"], "unavailable")
        self.assertEqual(
            report["unknown_permissions"], ["contents", "issues"]
        )
        self.assertEqual(report["missing"], {})
        self.assertIs(report["probes_ok"], True)
        self.assertIs(report["ok"], False)

    def test_unknown_granted_and_denied_variables_is_not_ok(self) -> None:
        variables_path = "/repos/acme/repo/actions/variables"
        gh = FakeGH(
            responses={
                variables_path: GitHubError(403, "Forbidden", variables_path)
            },
            default={},
        )
        installation = {"permissions": None, "source": "unavailable"}
        with mock.patch.object(
            ap, "installation_permissions", return_value=installation
        ):
            report = ap.build_report(gh, self.manifest, repo="acme/repo")
        self.assertIs(report["probes_ok"], False)
        self.assertIs(report["ok"], False)
        self.assertEqual(report["missing"], {"variables": "write"})

    def test_successful_variables_probe_overrides_incomplete_map(self) -> None:
        manifest = {
            "name": "test-app",
            "required_permissions": {"contents": "write", "variables": "write"},
        }
        installation = {
            "id": 1,
            "account": "acme",
            "permissions": {"contents": "write"},
            "source": "app-jwt",
        }
        with mock.patch.object(
            ap, "installation_permissions", return_value=installation
        ):
            report = ap.build_report(
                FakeGH(default={}), manifest, repo="acme/repo"
            )
        self.assertNotIn("variables", report["granted"])
        self.assertEqual(report["missing"], {})
        self.assertIs(report["probes_ok"], True)
        self.assertIs(report["ok"], True)


class FormatReportTest(unittest.TestCase):
    def test_unknown_granted_is_rendered_as_unknown(self) -> None:
        report = make_report(
            granted_source="unavailable",
            granted={},
            unknown_permissions=["contents"],
        )
        rendered = ap.format_report(report)
        self.assertIn("неизвестно", rendered)
        self.assertIn("нужен JWT App", rendered)
        self.assertIn("вывод по пробам", rendered)


class ReportHashTest(unittest.TestCase):
    def test_equal_reports_have_equal_hash(self) -> None:
        self.assertEqual(ap.report_hash(make_report()), ap.report_hash(make_report()))

    def test_different_missing_permissions_have_different_hash(self) -> None:
        first = make_report(ok=False, missing={"contents": "write"})
        second = make_report(ok=False, missing={"issues": "write"})
        self.assertNotEqual(ap.report_hash(first), ap.report_hash(second))

    def test_hash_is_stable_when_key_insertion_order_changes(self) -> None:
        first = {
            "ok": False,
            "missing": {"contents": "write", "issues": "read"},
            "insufficient": {},
            "granted": {"contents": "read", "issues": "write"},
        }
        second = {
            "granted": {"issues": "write", "contents": "read"},
            "insufficient": {},
            "missing": {"issues": "read", "contents": "write"},
            "ok": False,
        }
        self.assertEqual(ap.report_hash(first), ap.report_hash(second))


class PostReportToIssueTest(unittest.TestCase):
    comments_path = "/repos/acme/diary/issues/15/comments?per_page=100&page=1"
    post_path = "/repos/acme/diary/issues/15/comments"

    def test_no_previous_comments_posts_report(self) -> None:
        gh = FakeGH(responses={self.comments_path: []})
        report = make_report()
        result = ap.post_report_to_issue(gh, "acme/diary", 15, report)
        self.assertEqual(result, "posted")
        self.assertEqual(len(gh.posts), 1)
        path, payload = gh.posts[0]
        self.assertEqual(path, self.post_path)
        self.assertIn(
            f"<!-- app-permissions:sha={ap.report_hash(report)} -->",
            payload["body"],
        )

    def test_same_latest_marker_hash_is_unchanged(self) -> None:
        report = make_report()
        digest = ap.report_hash(report)
        gh = FakeGH(responses={
            self.comments_path: [
                {"body": f"<!-- app-permissions:sha={digest} -->\nстарый отчёт"}
            ]
        })
        result = ap.post_report_to_issue(gh, "acme/diary", 15, report)
        self.assertEqual(result, "unchanged")
        self.assertEqual(gh.posts, [])

    def test_different_marker_hash_posts_report(self) -> None:
        gh = FakeGH(responses={
            self.comments_path: [
                {"body": "<!-- app-permissions:sha=000000000000 -->\nстарый отчёт"}
            ]
        })
        result = ap.post_report_to_issue(gh, "acme/diary", 15, make_report())
        self.assertEqual(result, "posted")
        self.assertEqual(len(gh.posts), 1)

    def test_dedup_scans_all_comment_pages(self) -> None:
        # Дневник длиннее одной страницы: маркер последнего отчёта на второй
        # странице всё равно должен найтись, иначе публикуется дубликат.
        report = make_report()
        digest = ap.report_hash(report)
        gh = FakeGH(responses={
            self.comments_path: [
                {"body": f"комментарий {i}"} for i in range(100)
            ],
            "/repos/acme/diary/issues/15/comments?per_page=100&page=2": [
                {"body": f"<!-- app-permissions:sha={digest} -->\nпоследний"}
            ],
        })
        result = ap.post_report_to_issue(gh, "acme/diary", 15, report)
        self.assertEqual(result, "unchanged")
        self.assertEqual(gh.posts, [])

    def test_comment_read_error_still_posts(self) -> None:
        gh = FakeGH(
            responses={
                self.comments_path: GitHubError(500, "boom", self.comments_path)
            },
            default={},
        )
        result = ap.post_report_to_issue(gh, "acme/diary", 15, make_report())
        self.assertEqual(result, "posted")
        self.assertEqual(len(gh.posts), 1)


class MainTest(unittest.TestCase):
    manifest = {
        "name": "test-app",
        "required_permissions": {"contents": "write"},
    }

    def run_main(self, permissions, argv):
        gh = FakeGH(responses={
            "/installation": {
                "id": 1,
                "account": {"login": "acme"},
                "repository_selection": "all",
                "permissions": permissions,
            }
        })
        env = {
            "GH_TOKEN": "test-token",
            "MANAGE_APP_ID": "123",
            "MANAGE_APP_PRIVATE_KEY": "unused",
            "GITHUB_REPOSITORY_OWNER": "acme",
        }
        with mock.patch.dict(os.environ, env), mock.patch.object(
            ap, "GitHub", return_value=gh
        ) as github_cls, mock.patch.object(
            ap, "load_manifest", return_value=self.manifest
        ) as load_manifest, mock.patch.object(
            ap,
            "app_installations",
            return_value=[gh.responses["/installation"]],
        ), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = ap.main(argv)
        github_cls.assert_called_once_with(token="test-token")
        load_manifest.assert_called_once_with("unused.yml")
        return code

    def test_without_gh_token_exits_one(self) -> None:
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), redirect_stderr(stderr):
            code = ap.main([])
        self.assertEqual(code, 1)
        self.assertIn("GH_TOKEN", stderr.getvalue())

    def test_invalid_coordinates_exit_one_before_api(self) -> None:
        cases = (
            ("--repo", "not-a-repo"),
            ("--repo", "a/b/c"),
            ("--org", "bad org"),
            ("--post-to", "acme/diary#x"),
            ("--post-to", "acme#1"),
        )
        for flag, value in cases:
            with self.subTest(flag=flag, value=value):
                env = {"GH_TOKEN": "test-token"}
                argv = ["--manifest", "unused.yml", "--quiet"]
                if flag != "--org":
                    argv += ["--org", "acme"]
                argv += [flag, value]
                stderr = io.StringIO()
                with mock.patch.dict(os.environ, env), mock.patch.object(
                    ap, "GitHub"
                ) as github_cls, redirect_stderr(stderr):
                    code = ap.main(argv)
                self.assertEqual(code, 1)
                self.assertIn("ошибка", stderr.getvalue())
                github_cls.assert_not_called()

    def test_ok_report_exits_zero(self) -> None:
        code = self.run_main(
            {"contents": "write"},
            ["--manifest", "unused.yml", "--quiet"],
        )
        self.assertEqual(code, 0)

    def test_missing_permission_exits_one(self) -> None:
        code = self.run_main(
            {},
            ["--manifest", "unused.yml", "--quiet"],
        )
        self.assertEqual(code, 1)

    def test_missing_permission_with_report_exits_zero(self) -> None:
        code = self.run_main(
            {},
            ["--manifest", "unused.yml", "--quiet", "--report"],
        )
        self.assertEqual(code, 0)

    def test_jwt_exception_is_fail_closed_exit_code(self) -> None:
        # JWT-источник недоступен → granted unknown → ok=False → exit 1 без
        # --report, даже если пробы зелёные (unknown ≠ ok).
        variables_path = "/repos/acme/repo/actions/variables"
        denied = GitHubError(403, "Forbidden", variables_path)
        cases = (
            ("successful probes", {}, [], 1),
            ("denied probe", {variables_path: denied}, [], 1),
            ("denied probe with --report", {variables_path: denied}, ["--report"], 0),
            ("successful probes with --report", {}, ["--report"], 0),
        )
        for name, responses, extra_argv, expected in cases:
            with self.subTest(name=name):
                gh = FakeGH(responses=responses, default={})
                env = {
                    "GH_TOKEN": "test-token",
                    "MANAGE_APP_ID": "123",
                    "MANAGE_APP_PRIVATE_KEY": "unused",
                    "GITHUB_REPOSITORY_OWNER": "acme",
                }
                stderr = io.StringIO()
                with mock.patch.dict(os.environ, env), mock.patch.object(
                    ap, "GitHub", return_value=gh
                ), mock.patch.object(
                    ap, "load_manifest", return_value=self.manifest
                ), mock.patch.object(
                    ap, "app_installations", side_effect=RuntimeError("bad JWT")
                ), redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                    code = ap.main(
                        [
                            "--manifest",
                            "unused.yml",
                            "--repo",
                            "acme/repo",
                            "--quiet",
                            *extra_argv,
                        ]
                    )
                self.assertEqual(code, expected)
                self.assertIn("JWT-источник недоступен", stderr.getvalue())
                self.assertIn("bad JWT", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
