#!/usr/bin/env python3
"""Напечатать одноразовую ссылку создания Admin App по манифесту."""
from __future__ import annotations

import base64
import sys
import urllib.parse
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = Path(__file__).with_name("app-manifest.yml")
SETTINGS = ROOT / "settings.yml"


def main() -> int:
    if not MANIFEST.exists():
        print(f"error: manifest not found: {MANIFEST}", file=sys.stderr)
        return 1
    owner = "free-autonomy-harness"
    if SETTINGS.exists():
        data = yaml.safe_load(SETTINGS.read_text(encoding="utf-8")) or {}
        if isinstance(data, dict) and data.get("owner"):
            owner = str(data["owner"])
    encoded = base64.b64encode(MANIFEST.read_bytes()).decode("ascii")
    url = (
        f"https://github.com/organizations/{urllib.parse.quote(owner, safe='')}/apps/new?manifest="
        + urllib.parse.quote(encoded, safe="")
    )
    print(url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
