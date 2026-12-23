#!/usr/bin/env python3
"""Применение auto-channel proposals merge-train'а (T133(2)).

merge-train остаётся read-only: он детектит merge-ready PR без канала и
кладёт готовый policy-драфт в plan artifact (``merge-train-plan.json``).
Этот скрипт -- исполняющая часть ОТДЕЛЬНОГО workflow'а
(``.github/workflows/auto-channel.yml``):

``extract``
    plan JSON -> строго валидированные proposals.  Artifact -- данные, не
    код: тексты не исполняются, поля проверяются форматами (channel id,
    canonical owner/repo, exact head SHA, ref, непустые пути).

``apply`` / ``apply-all``
    Один (или все) proposal'ы: live head обязан совпасть с proposal'ом;
    открытая policy-PR на тот же канал/ветку -> skip; иначе -- ветка от
    ``origin/main``, ``channel_gen add --write`` (манифест + guard самим
    генератором), offline strict gate, commit/push, PR, затем
    ``channel_gen self --pr <N> --write`` (self-канал policy-PR добавляется
    ПОСЛЕДНИМ блоком), снова offline strict gate, commit/push.

git/gh идут через инъекцию ``Runner`` (в тестах -- fake или реальный git),
channel_gen вызывается как модуль -- тот же код, что и CLI.  Токены читаются
из env workflow'а, никогда не печатаются и не попадают в argv.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import channel_gen as cg  # noqa: E402
import manual_dev_merge as mdm  # noqa: E402
from gh import GitHub, GitHubError  # noqa: E402

SELF_REPO = cg.SELF_REPO
POLICY_FILES = ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py")
AUTO_CHANNEL_MARKER = "[auto-channel]"
AUTO_BRANCH_PREFIX = "auto/channel/"
# Git identity для policy-коммитов: в CI runner'е global config нет,
# без неё первый же `git commit` падает (128 Author identity unknown).
GIT_IDENTITY_NAME = "free-autonomy-harness-settings[bot]"
GIT_IDENTITY_EMAIL = "free-autonomy-harness-settings[bot]@users.noreply.github.com"
CHANNEL_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
# gh pr list по умолчанию отдаёт 30 записей: для дедупа нужен ПОЛНЫЙ список
# открытых policy-PR, поэтому лимит задаётся явно (потолок search API -- 1000).
OPEN_PR_LIST_LIMIT = 1000


class AutoChannelError(RuntimeError):
    """Fail-closed отказ: proposal не применяется."""


# ------------------------------------------------------------------ proposals
@dataclass(frozen=True)
class Proposal:
    """Валидированный proposal из plan artifact (только данные)."""

    channel_id: str
    repository: str
    pr: int
    head_ref: str
    head_sha: str
    native_checks: tuple[str, ...]
    allowed_paths: tuple[str, ...]
    review_run_id: int
    manifest_text: str
    guard_text: str
    pr_title: str
    pr_body: str

    @classmethod
    def from_dict(cls, raw: Any) -> "Proposal":
        if not isinstance(raw, dict):
            raise AutoChannelError("proposal должен быть объектом")
        channel_id = raw.get("channel_id")
        if not isinstance(channel_id, str) or not CHANNEL_ID_RE.fullmatch(channel_id):
            raise AutoChannelError(f"proposal channel_id некорректен: {channel_id!r}")
        repository = raw.get("repository")
        if not isinstance(repository, str) or not mdm.REPO_RE.fullmatch(repository):
            raise AutoChannelError(
                f"proposal {channel_id}: repository некорректен: {repository!r}"
            )
        number = raw.get("pr")
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            raise AutoChannelError(f"proposal {channel_id}: pr некорректен: {number!r}")
        head_sha = raw.get("head_sha")
        if not isinstance(head_sha, str) or not mdm.SHA_RE.fullmatch(head_sha):
            raise AutoChannelError(
                f"proposal {channel_id}: head_sha не exact 40-hex: {head_sha!r}"
            )
        head_ref = raw.get("head_ref")
        if not isinstance(head_ref, str) or not mdm.REF_RE.fullmatch(head_ref):
            raise AutoChannelError(
                f"proposal {channel_id}: head_ref некорректен: {head_ref!r}"
            )
        native = raw.get("native_checks")
        if (
            not isinstance(native, list)
            or not native
            or not all(isinstance(name, str) and name for name in native)
            or len(set(native)) != len(native)
        ):
            raise AutoChannelError(
                f"proposal {channel_id}: native_checks должны быть непустым "
                f"уникальным списком строк: {native!r}"
            )
        paths = raw.get("allowed_paths")
        if not isinstance(paths, list) or not paths:
            raise AutoChannelError(
                f"proposal {channel_id}: allowed_paths пуст (unrestricted запрещён)"
            )
        for path in paths:
            if (
                not isinstance(path, str)
                or not path
                or path != path.strip()
                or path.startswith(("/", "./"))
                or "\\" in path
                or any(part in ("", ".", "..") for part in path.split("/"))
            ):
                raise AutoChannelError(
                    f"proposal {channel_id}: небезопасный allowed path {path!r}"
                )
        review_run_id = raw.get("review_run_id")
        if (
            isinstance(review_run_id, bool)
            or not isinstance(review_run_id, int)
            or review_run_id < 0
        ):
            raise AutoChannelError(
                f"proposal {channel_id}: review_run_id некорректен: {review_run_id!r}"
            )
        manifest_text = raw.get("manifest_text")
        guard_text = raw.get("guard_text")
        for name, value in (
            ("manifest_text", manifest_text),
            ("guard_text", guard_text),
        ):
            if not isinstance(value, str) or not value.strip():
                raise AutoChannelError(
                    f"proposal {channel_id}: {name} пуст -- драфт не сформирован"
                )
        pr_title = raw.get("pr_title")
        marker = f"{AUTO_CHANNEL_MARKER} {channel_id}"
        if not isinstance(pr_title, str) or not pr_title.startswith(marker):
            raise AutoChannelError(
                f"proposal {channel_id}: pr_title обязан начинаться с {marker!r}: "
                f"{pr_title!r}"
            )
        pr_body = raw.get("pr_body")
        if not isinstance(pr_body, str):
            raise AutoChannelError(f"proposal {channel_id}: pr_body не строка")
        return cls(
            channel_id=channel_id,
            repository=repository,
            pr=number,
            head_ref=head_ref,
            head_sha=head_sha,
            native_checks=tuple(native),
            allowed_paths=tuple(paths),
            review_run_id=review_run_id,
            manifest_text=manifest_text,
            guard_text=guard_text,
            pr_title=pr_title,
            pr_body=pr_body,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "channel_id": self.channel_id,
            "repository": self.repository,
            "pr": self.pr,
            "head_ref": self.head_ref,
            "head_sha": self.head_sha,
            "native_checks": list(self.native_checks),
            "allowed_paths": list(self.allowed_paths),
            "review_run_id": self.review_run_id,
            "manifest_text": self.manifest_text,
            "guard_text": self.guard_text,
            "pr_title": self.pr_title,
            "pr_body": self.pr_body,
        }


def extract_proposals(plan: Any) -> list[Proposal]:
    """Proposals из plan JSON; невалидный элемент -- отказ (fail-closed)."""
    if not isinstance(plan, dict):
        raise AutoChannelError("plan должен быть объектом")
    auto = plan.get("auto_channels")
    if not isinstance(auto, dict) or auto.get("enabled") is not True:
        return []
    raw = auto.get("proposed") or []
    if not isinstance(raw, list):
        raise AutoChannelError("auto_channels.proposed должен быть списком")
    proposals = [Proposal.from_dict(item) for item in raw]
    ids = [proposal.channel_id for proposal in proposals]
    if len(set(ids)) != len(ids):
        raise AutoChannelError(f"дубли channel_id в proposals: {sorted(ids)}")
    return proposals


def proposal_branch(proposal: Proposal) -> str:
    """Детерминированная ветка: auto/channel/<repo-slug>-<pr>-<sha12>."""
    slug = proposal.repository.split("/", 1)[-1]
    return f"{AUTO_BRANCH_PREFIX}{slug}-{proposal.pr}-{proposal.head_sha[:12]}"


# --------------------------------------------------------------------- runner
@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


class Runner:
    """Обёртка subprocess для git/gh; в тестах подменяется.

    ``gh_env`` подмешивается только gh-командам: gh получает write-токен
    (APP_TOKEN), а git пушит credentials'ами checkout'а. Токен никогда не
    передаётся аргументом командной строки.
    """

    def __init__(self, gh_env: Mapping[str, str] | None = None) -> None:
        self.gh_env = dict(gh_env or {})

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | str | None = None,
        check: bool = False,
    ) -> CommandResult:
        env = dict(os.environ)
        if argv and argv[0] == "gh":
            env.update(self.gh_env)
        proc = subprocess.run(
            list(argv),
            cwd=str(cwd) if cwd is not None else None,
            env=env,
            capture_output=True,
            text=True,
        )
        result = CommandResult(proc.returncode, proc.stdout, proc.stderr)
        if check and result.returncode != 0:
            raise AutoChannelError(
                f"{' '.join(argv[:2])} завершилась {result.returncode}: "
                f"{(result.stderr or result.stdout).strip()[:400]}"
            )
        return result


def _ensure_git_identity(env: dict[str, str] | None = None) -> None:
    """Задать author/committer identity, если окружение её не задаёт.

    Runner копирует ``os.environ`` на каждый вызов, поэтому setdefault
    здесь до apply-цикла покрывает все commit'ы apply и self-шага.
    Явные значения вызывающего не перезаписываются.
    """
    target = os.environ if env is None else env
    target.setdefault("GIT_AUTHOR_NAME", GIT_IDENTITY_NAME)
    target.setdefault("GIT_AUTHOR_EMAIL", GIT_IDENTITY_EMAIL)
    target.setdefault("GIT_COMMITTER_NAME", GIT_IDENTITY_NAME)
    target.setdefault("GIT_COMMITTER_EMAIL", GIT_IDENTITY_EMAIL)


# ----------------------------------------------------------------------- apply
def _generator(read_client: Any, root: Path) -> cg.ChannelGen:
    return cg.ChannelGen(
        cg.ApiCache(read_client),
        cg.PolicyManifest(Path(root) / POLICY_FILES[0]),
        cg.GuardTest(Path(root) / POLICY_FILES[1]),
    )


def _offline_gate(generator: cg.ChannelGen) -> None:
    result = generator.check(offline=True, strict=True, require_guard=True)
    errors = [
        f"{finding.code} {finding.channel}: {finding.detail}"
        for finding in result.findings
        if finding.effective_severity(True) == "error"
    ]
    if errors:
        raise AutoChannelError("offline gate: " + "; ".join(errors[:5]))


def apply_proposal(
    proposal: Proposal,
    *,
    runner: Runner,
    root: Path,
    read_client: Any,
    out: Callable[[str], None] = print,
) -> str:
    """Применить один proposal; вернуть "opened ..." или "skipped: ...".

    Любая неоднозначность -- skip или AutoChannelError, never force:
    live head не совпал, policy-PR уже открыта, ветка уже существует.
    """
    root = Path(root)
    branch = proposal_branch(proposal)
    marker = f"{AUTO_CHANNEL_MARKER} {proposal.channel_id}"
    branch_group = branch.rsplit("-", 1)[0] + "-"

    live = None
    try:
        live = cg.get_pull(
            cg.ApiCache(read_client), proposal.repository, proposal.pr
        )
    except GitHubError as exc:
        raise AutoChannelError(
            f"live PR {proposal.repository}#{proposal.pr} не читается: "
            f"HTTP {exc.status}"
        ) from exc
    live_sha = str((live.get("head") or {}).get("sha") or "")
    if live_sha != proposal.head_sha:
        return (
            f"skipped: live head {live_sha[:12] or 'missing'} != proposal "
            f"{proposal.head_sha[:12]}"
        )

    listed = runner.run(
        [
            "gh",
            "pr",
            "list",
            "--repo",
            SELF_REPO,
            "--state",
            "open",
            "--json",
            "number,title,headRefName",
            "--limit",
            str(OPEN_PR_LIST_LIMIT),
        ],
        cwd=root,
        check=True,
    )
    try:
        open_prs = json.loads(listed.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise AutoChannelError(f"gh pr list: не JSON: {exc}") from exc
    for item in open_prs if isinstance(open_prs, list) else []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "")
        head = str(item.get("headRefName") or "")
        if marker in title or head.startswith(branch_group):
            return (
                f"skipped: открытая policy-PR #{item.get('number')} уже "
                f"покрывает {proposal.channel_id}"
            )

    remote = runner.run(
        ["git", "ls-remote", "--heads", "origin", branch], cwd=root, check=True
    )
    if remote.stdout.strip():
        return f"skipped: ветка {branch} уже существует без PR (нужно ручное решение)"

    runner.run(["git", "fetch", "origin", "main"], cwd=root, check=True)
    runner.run(["git", "checkout", "-B", branch, "origin/main"], cwd=root, check=True)
    pushed = False
    pr_created = False
    try:
        generator = _generator(read_client, root)
        outcome = generator.add(proposal.repository, [proposal.pr], write=True)
        if outcome.refused:
            detail = next(
                (a.detail for a in outcome.actions if a.action == "refused"), ""
            )
            raise AutoChannelError(f"channel_gen add refused: {detail}")
        if not outcome.changed:
            # Канал появился в main между train и apply (или дрейф уже
            # покрыт другой записью): channel_gen ничего не записал, и
            # commit ниже упал бы на пустом diff. Это skip, не ошибка.
            return (
                "skipped: channel_gen add no-op -- канал уже существует, "
                "коммит не создаётся"
            )
        _offline_gate(_generator(read_client, root))
        runner.run(["git", "add", *POLICY_FILES], cwd=root, check=True)
        runner.run(
            [
                "git",
                "commit",
                "-m",
                f"policy: auto-channel {proposal.channel_id} for "
                f"{proposal.repository}#{proposal.pr}",
            ],
            cwd=root,
            check=True,
        )
        runner.run(["git", "push", "-u", "origin", branch], cwd=root, check=True)
        pushed = True
        runner.run(
            [
                "gh",
                "pr",
                "create",
                "--repo",
                SELF_REPO,
                "--base",
                "main",
                "--head",
                branch,
                "--title",
                proposal.pr_title,
                "--body",
                proposal.pr_body,
            ],
            cwd=root,
            check=True,
        )
        viewed = runner.run(
            [
                "gh",
                "pr",
                "view",
                branch,
                "--repo",
                SELF_REPO,
                "--json",
                "number,url",
            ],
            cwd=root,
            check=True,
        )
        try:
            created = json.loads(viewed.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise AutoChannelError(f"gh pr view: не JSON: {exc}") from exc
        number = created.get("number") if isinstance(created, dict) else None
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            raise AutoChannelError(f"gh pr view: нет номера PR: {created!r}")
        pr_created = True
        generator = _generator(read_client, root)
        self_outcome = generator.self_channel(number, write=True)
        if self_outcome.refused:
            detail = next(
                (a.detail for a in self_outcome.actions if a.action == "refused"),
                "",
            )
            raise AutoChannelError(f"channel_gen self refused: {detail}")
        _offline_gate(_generator(read_client, root))
        blocks = cg.PolicyManifest(root / POLICY_FILES[0]).blocks
        expected_last = f"fah-manage-settings-{number}"
        if not blocks or blocks[-1].channel_id != expected_last:
            last = blocks[-1].channel_id if blocks else "none"
            raise AutoChannelError(
                "self-канал обязан быть последним блоком манифеста: "
                f"last={last!r} != {expected_last!r}"
            )
        runner.run(["git", "add", *POLICY_FILES], cwd=root, check=True)
        runner.run(
            [
                "git",
                "commit",
                "-m",
                f"policy: self-channel for PR #{number} (channel_gen self)",
            ],
            cwd=root,
            check=True,
        )
        runner.run(["git", "push"], cwd=root, check=True)
        # Тело PR обязано описывать финальный diff: целевой канал + self-канал
        # одним PR (счётчики guard-теста +2). Без этого независимый reviewer
        # отклоняет PR как scope mismatch (тело обещает один канал, diff -- два).
        updated_body = (
            proposal.pr_body.rstrip()
            + "\n\n## Self-канал этого policy-PR\n\n"
            + f"- self-канал: `{expected_last}` — последний блок манифеста "
            + "(добавлен `channel_gen self` вторым коммитом, форма записи "
            + "ровно по `_validate_new_self_channel`).\n"
            + "- целевой канал и self-канал приходят одним PR осознанно: "
            + "guard-счётчики увеличены на 2 записи.\n"
            + "- Verified head в комментариях манифеста — audit only: "
            + "merger перепроверяет live exact head перед merge.\n"
        )
        runner.run(
            [
                "gh",
                "pr",
                "edit",
                str(number),
                "--repo",
                SELF_REPO,
                "--body",
                updated_body,
            ],
            cwd=root,
            check=True,
        )
        url = created.get("url") if isinstance(created, dict) else None
        out(
            f"opened {url or '#' + str(number)}: {proposal.channel_id} "
            f"+ self-channel {expected_last}"
        )
        return f"opened {url or '#' + str(number)}"
    except Exception:
        if pushed and not pr_created:
            # Ветку без PR не оставляем: следующий цикл не должен упираться в
            # «ветка существует». Сбой удаления не маскирует исходную ошибку.
            runner.run(["git", "push", "origin", "--delete", branch], cwd=root)
        raise


# ------------------------------------------------------------------------ main
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Применение auto-channel proposals merge-train'а."
    )
    parser.add_argument("command", choices=("extract", "apply", "apply-all"))
    parser.add_argument("--plan", required=True, help="merge-train-plan.json")
    parser.add_argument(
        "--channel-id", default="", help="apply: какой proposal применить"
    )
    parser.add_argument("--out", default="", help="extract: куда сохранить JSON")
    return parser


def main(
    argv: list[str] | None = None,
    *,
    runner: Runner | None = None,
    read_client: Any = None,
    root: Path | str | None = None,
    out: Callable[[str], None] = print,
) -> int:
    args = build_parser().parse_args(argv)
    root_path = Path(root or os.getcwd())
    try:
        plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
        proposals = extract_proposals(plan)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"auto_channel: plan не читается: {exc}", file=sys.stderr)
        return 2
    except AutoChannelError as exc:
        print(f"auto_channel: {exc}", file=sys.stderr)
        return 2
    if args.command == "extract":
        payload = json.dumps(
            [proposal.as_dict() for proposal in proposals],
            ensure_ascii=False,
            indent=2,
        )
        if args.out:
            Path(args.out).write_text(payload + "\n", encoding="utf-8")
        else:
            print(payload)
        return 0
    if args.command == "apply":
        proposals = [
            proposal
            for proposal in proposals
            if proposal.channel_id == args.channel_id
        ]
        if len(proposals) != 1:
            print(
                "auto_channel: --channel-id должен выбрать ровно один proposal "
                f"({args.channel_id!r})",
                file=sys.stderr,
            )
            return 2
    _ensure_git_identity()
    if runner is None:
        write_token = os.environ.get("APP_TOKEN") or os.environ.get("GH_TOKEN") or ""
        runner = Runner({"GH_TOKEN": write_token} if write_token else {})
    if read_client is None:
        read_token = (
            os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
        )
        read_client = GitHub(token=read_token)
    failures = 0
    for proposal in proposals:
        try:
            outcome = apply_proposal(
                proposal,
                runner=runner,
                root=root_path,
                read_client=read_client,
                out=out,
            )
        except AutoChannelError as exc:
            failures += 1
            out(f"{proposal.channel_id}: ERROR {exc}")
            continue
        out(f"{proposal.channel_id}: {outcome}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
