from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from apply import apply_pages, main  # noqa: E402
from gh import GitHubError  # noqa: E402


class FakeAPI:
    def __init__(self, pages=None) -> None:
        self.pages = pages
        self.posts: list[tuple[str, dict]] = []
        self.puts: list[tuple[str, dict]] = []

    def get(self, path: str) -> object:
        if path.endswith("/pages"):
            if self.pages is None:
                raise GitHubError(404, "Not Found", path)
            return self.pages
        raise AssertionError(f"unexpected path {path}")

    def post(self, path: str, data: dict) -> None:
        self.posts.append((path, data))

    def put(self, path: str, data: dict) -> None:
        self.puts.append((path, data))


def manifest(entries: list[dict]) -> dict:
    return {"repositories": entries}


class PagesTest(unittest.TestCase):
    def test_switches_legacy_to_workflow(self) -> None:
        api = FakeAPI({"build_type": "legacy", "source": {"branch": "main", "path": "/"}})
        changed = apply_pages(api, manifest([
            {"repo": "o/harness-sandbox", "pages": {"enabled": True, "build_type": "workflow"}},
        ]))
        self.assertEqual(changed, 1)
        path, payload = api.puts[0]
        self.assertEqual(path, "/repos/o/harness-sandbox/pages")
        self.assertEqual(payload, {"build_type": "workflow"})

    def test_creates_site_when_missing(self) -> None:
        api = FakeAPI(None)
        changed = apply_pages(api, manifest([
            {"repo": "o/harness-sandbox", "pages": {"enabled": True}},
        ]))
        self.assertEqual(changed, 1)
        path, payload = api.posts[0]
        self.assertEqual(path, "/repos/o/harness-sandbox/pages")
        self.assertEqual(payload, {"build_type": "workflow"})

    def test_already_workflow_is_noop(self) -> None:
        api = FakeAPI({"build_type": "workflow"})
        changed = apply_pages(api, manifest([
            {"repo": "o/harness-sandbox", "pages": {"enabled": True, "build_type": "workflow"}},
        ]))
        self.assertEqual(changed, 0)
        self.assertEqual(api.puts, [])

    def test_disabled_pages_is_skipped(self) -> None:
        api = FakeAPI({"build_type": "legacy"})
        changed = apply_pages(api, manifest([
            {"repo": "o/harness-sandbox", "pages": {"enabled": False}},
            {"repo": "o/harness-core"},
        ]))
        self.assertEqual(changed, 0)
        self.assertEqual(api.puts, [])
        self.assertEqual(api.posts, [])

    def test_api_error_does_not_break_others(self) -> None:
        class Failing(FakeAPI):
            def get(self, path: str) -> object:
                if path.endswith("/pages"):
                    raise GitHubError(500, "boom", path)
                raise AssertionError(path)

        api = Failing()
        changed = apply_pages(api, manifest([
            {"repo": "o/harness-sandbox", "pages": {"enabled": True}},
        ]))
        self.assertEqual(changed, 0)


class PagesTokenTest(unittest.TestCase):
    def test_only_pages_without_token_is_a_skip_not_an_error(self) -> None:
        # Admin App может не иметь права Pages: тогда шаг Pages не должен
        # ронять workflow (он continue-on-error), но и не должен «падать».
        import os

        old = os.environ.pop("GH_TOKEN", None)
        old_git = os.environ.pop("GITHUB_TOKEN", None)
        try:
            code = main(["--only-pages", "--manifest", str(ROOT / "settings.yml")])
        finally:
            if old is not None:
                os.environ["GH_TOKEN"] = old
            if old_git is not None:
                os.environ["GITHUB_TOKEN"] = old_git
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
