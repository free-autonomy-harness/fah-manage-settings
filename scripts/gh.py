#!/usr/bin/env python3
"""Минимальный GitHub REST-клиент для manage-settings (только stdlib)."""
from __future__ import annotations

import datetime
import email.utils
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

API = "https://api.github.com"
USER_AGENT = "free-autonomy-harness-settings"
# Ответы REST API (PR/файлы/contents/comments) — недоверенный вход из PR и
# registry; самые большие реальные ответы — единицы МиБ. 16 МиБ с запасом,
# больше — fail-closed до json.loads (не читаем тело целиком).
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
# Тело HTTP-ошибки GitHub идёт только в текст сообщения (GitHubError.body
# затем режется до 600 символов) — читаем ограниченный префикс.
MAX_ERROR_BODY_BYTES = 64 * 1024


def parse_retry_after(raw: Any) -> float | None:
    """Retry-After -> секунды ожидания (число секунд или HTTP-date).

    GitHub отдаёт заголовок и числом секунд, и HTTP-date.  Мусор/прошлая
    дата/отрицательное число -> None (вызывающий возьмёт свой backoff).
    """
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        pass
    else:
        if seconds != seconds or seconds < 0:  # NaN или отрицательное
            return None
        return seconds
    try:
        when = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    delta = (
        when - datetime.datetime.now(datetime.timezone.utc)
    ).total_seconds()
    return max(0.0, delta)


class GitHubError(RuntimeError):
    def __init__(
        self,
        status: int,
        body: str,
        url: str = "",
        retry_after: float | None = None,
    ) -> None:
        self.status = status
        self.body = body
        self.url = url
        # Секунды из Retry-After (если сервер их прислал): merger делает по
        # ним backoff вместо своего дефолта.
        self.retry_after = retry_after
        super().__init__(f"GitHub API {status} for {url}: {body[:600]}")


class GitHub:
    def __init__(self, token: str | None = None) -> None:
        self.token = (token or os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()

    def request(self, method: str, path: str, data: Any = None) -> Any:
        url = path if path.startswith("http") else API + path
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        body = None
        if data is not None:
            body = json.dumps(data).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                payload = resp.read(MAX_RESPONSE_BYTES + 1)
                if len(payload) > MAX_RESPONSE_BYTES:
                    raise RuntimeError(
                        f"GitHub API response too large for {url} "
                        f"(> {MAX_RESPONSE_BYTES} bytes; fail-closed)"
                    )
        except urllib.error.HTTPError as exc:
            headers = exc.headers or {}
            body = exc.read(MAX_ERROR_BODY_BYTES).decode("utf-8", "replace")
            raise GitHubError(
                exc.code,
                body,
                url,
                retry_after=parse_retry_after(headers.get("Retry-After")),
            ) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"network error for {url}: {exc.reason}") from exc
        if not payload:
            return None
        try:
            return json.loads(payload)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"invalid JSON from {url}: {payload[:200]!r}") from exc

    def get(self, path: str) -> Any:
        return self.request("GET", path)

    def post(self, path: str, data: Any = None) -> Any:
        return self.request("POST", path, data)

    def put(self, path: str, data: Any = None) -> Any:
        return self.request("PUT", path, data)

    def patch(self, path: str, data: Any = None) -> Any:
        return self.request("PATCH", path, data)

    def delete(self, path: str) -> Any:
        return self.request("DELETE", path)

    def branch(self, repo: str, branch: str) -> Any:
        return self.get(f"/repos/{repo}/branches/{urllib.parse.quote(branch, safe='')}")

    def ref(self, repo: str, branch: str) -> Any:
        return self.get(f"/repos/{repo}/git/ref/heads/{urllib.parse.quote(branch, safe='')}")

    def create_branch(self, repo: str, branch: str, sha: str) -> Any:
        return self.post(f"/repos/{repo}/git/refs", {"ref": f"refs/heads/{branch}", "sha": sha})

    def delete_branch(self, repo: str, branch: str) -> None:
        self.delete(f"/repos/{repo}/git/refs/heads/{urllib.parse.quote(branch, safe='')}")

    def list_issues(self, repo: str, *, state: str, labels: str) -> list[dict[str, Any]]:
        params = {
            "state": state,
            "labels": labels,
            "per_page": "100",
            "sort": "created",
            "direction": "asc",
        }
        out: list[dict[str, Any]] = []
        page = 1
        while True:
            params["page"] = str(page)
            raw = self.get(f"/repos/{repo}/issues?{urllib.parse.urlencode(params)}") or []
            out.extend(x for x in raw if "pull_request" not in x)
            if len(raw) < 100:
                break
            page += 1
        return out
