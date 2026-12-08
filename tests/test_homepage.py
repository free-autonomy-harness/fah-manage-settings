from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from apply import apply_homepage  # noqa: E402
from gh import GitHubError  # noqa: E402


class FakeAPI:
    def __init__(self, homepage: str = "") -> None:
        self.homepage = homepage
        self.patches: list[tuple[str, dict]] = []

    def get(self, path: str) -> object:
        if path.startswith("/repos/"):
            return {"homepage": self.homepage}
        raise AssertionError(f"unexpected path {path}")

    def patch(self, path: str, data: dict) -> None:
        self.patches.append((path, data))


class HomepageTest(unittest.TestCase):
    def test_sets_homepage_from_pages_enabled(self) -> None:
        api = FakeAPI(homepage="")
        changed = apply_homepage(api, {
            "owner": "acme",
            "repositories": [
                {"repo": "acme/site", "pages": {"enabled": True}},
            ],
        })
        self.assertEqual(changed, 1)
        path, payload = api.patches[0]
        self.assertEqual(path, "/repos/acme/site")
        self.assertEqual(payload, {"homepage": "https://acme.github.io/site/"})

    def test_noop_when_homepage_matches(self) -> None:
        api = FakeAPI(homepage="https://acme.github.io/site/")
        changed = apply_homepage(api, {
            "owner": "acme",
            "repositories": [
                {"repo": "acme/site", "pages": {"enabled": True}},
            ],
        })
        self.assertEqual(changed, 0)
        self.assertEqual(api.patches, [])

    def test_explicit_homepage_wins(self) -> None:
        api = FakeAPI(homepage="")
        changed = apply_homepage(api, {
            "owner": "acme",
            "repositories": [
                {"repo": "acme/other", "homepage": "https://example.com/"},
            ],
        })
        self.assertEqual(changed, 1)
        self.assertEqual(api.patches[0][1], {"homepage": "https://example.com/"})

    def test_skips_repos_without_site(self) -> None:
        api = FakeAPI(homepage="")
        changed = apply_homepage(api, {
            "owner": "acme",
            "repositories": [{"repo": "acme/lib"}],
        })
        self.assertEqual(changed, 0)
        self.assertEqual(api.patches, [])

    def test_missing_repo_is_soft_skipped(self) -> None:
        class MissingAPI(FakeAPI):
            def get(self, path: str) -> object:
                raise GitHubError(404, "Not Found", path)

        api = MissingAPI()
        changed = apply_homepage(api, {
            "owner": "acme",
            "repositories": [{"repo": "acme/site", "pages": {"enabled": True}}],
        })
        self.assertEqual(changed, 0)
        self.assertEqual(api.patches, [])


if __name__ == "__main__":
    unittest.main()
