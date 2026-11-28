#!/usr/bin/env python3
"""Напечатать одноразовую ссылку создания Admin App по манифесту."""
from __future__ import annotations

import base64
import sys
import urllib.parse
from pathlib import Path

MANIFEST = Path(__file__).with_name("app-manifest.yml")


def main() -> int:
    if not MANIFEST.exists():
        print(f"error: manifest not found: {MANIFEST}", file=sys.stderr)
        return 1
    encoded = base64.b64encode(MANIFEST.read_bytes()).decode("ascii")
    url = "https://github.com/organizations/free-autonomy-harness/apps/new?manifest=" + urllib.parse.quote(encoded, safe="")
    print(url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
