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

``lifecycle``
    Проход по ОТКРЫТЫМ auto-channel policy-PR, независимо от proposals:
    это второй порядок deadlock fah-core#407 -- merge-train блокирует канал,
    пока он есть в открытой policy-PR (PolicyDraftIndex), а dirty policy-PR
    никто не перебазирует, поэтому канал не попадает в main никогда.  Своя
    auto-PR (ветка ``auto/channel/*``, автор settings bot, маркер в title):
    свежая clean не трогается; dirty/behind -- merge ``origin/main`` в ветку,
    self-канал перегенерируется ``channel_gen self``, offline strict gate,
    push, audit в теле PR.  Конфликт merge или непроходимый gate --
    пересборка ветки на свежем main (тот же PR); если канал больше нельзя
    перенести (уже в main, head_ref занят, source PR мёртв) -- PR
    закрывается с audit-комментарием.  Устаревший набор (сменился head
    source PR) -- закрыть и открыть новый PR с актуальным именем ветки.
    Дубликаты на тот же канал закрываются (остаётся лучший).  Уважается
    ``HARNESS_PAUSED``: только явный false разрешает запись.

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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import channel_gen as cg  # noqa: E402
import manual_dev_merge as mdm  # noqa: E402
from gh import GitHub, GitHubError  # noqa: E402
from merge_train import MAX_ARTIFACT_BYTES, review_fix_ledger_state  # noqa: E402

SELF_REPO = cg.SELF_REPO
POLICY_FILES = ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py")
# Heartbeat: после изменений (создан/обновлён/закрыт policy-PR) auto-channel
# будит merge-train workflow_dispatch'ем с dry_run=false. Без изменений
# dispatch не делается -- цепочка train -> auto-channel -> train затухает за
# один пустой цикл, петли нет. Workflow лежит только в main (App-токен с
# actions: write), поля события не интерполируются.
TRAIN_WORKFLOW_FILE = "merge-train.yml"
TRAIN_HEARTBEAT_REF = "main"
_CHANGED_LIFECYCLE_RE = re.compile(
    r"^#\d+: (updated|rebuilt|recreated|closed) "
)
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
# Поля списка PR: дедупу нужны только number/title/headRefName, lifecycle --
# ещё mergeability/base/author, чтобы не трогать чужое и свежее.
OPEN_PR_FIELDS = (
    "number,title,headRefName,headRepositoryOwner,isCrossRepository,"
    "author,mergeable,mergeStateStatus,baseRefName,headRefOid,body"
)
PAUSE_ENV = "HARNESS_PAUSED"
# Бюджет обновлений за прогон: один refresh -- несколько git/gh вызовов;
# остаток обрабатывает следующий цикл, а rate-limit не обходится ретраями.
LIFECYCLE_BUDGET = 20
LIFECYCLE_MARKER = "<!-- auto-channel-lifecycle -->"
LIFECYCLE_SECTION_END = "<!-- /auto-channel-lifecycle -->"
# Маркеры коммитов, которые lifecycle/apply оставляет на ветке policy-PR
# (rebuild/refresh/self-channel/merge-main). Один источник имён: merger
# (manual_dev_merge) по ним узнаёт «свежесобранный» head и не шлёт review-fix
# dispatch на ветку, которая вот-вот уедет (гонка 26.12).
COMMIT_MARKER_REBUILD = "policy: rebuild auto-channel"
COMMIT_MARKER_SELF_REBUILD = "policy: refresh self-channel"
COMMIT_MARKER_MERGE_MAIN = "auto-channel lifecycle)"
AC_COMMIT_MARKERS = (
    COMMIT_MARKER_REBUILD,
    COMMIT_MARKER_SELF_REBUILD,
    COMMIT_MARKER_MERGE_MAIN,
)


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


def policy_branch(repository: str, pr: int, head_sha: str) -> str:
    """Детерминированная ветка: auto/channel/<repo-slug>-<pr>-<sha12>."""
    slug = repository.split("/", 1)[-1]
    return f"{AUTO_BRANCH_PREFIX}{slug}-{pr}-{head_sha[:12]}"


def proposal_branch(proposal: Proposal) -> str:
    return policy_branch(proposal.repository, proposal.pr, proposal.head_sha)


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

    for item in list_open_prs(runner, root):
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

    return open_policy_pr(
        runner=runner,
        root=root,
        read_client=read_client,
        channel_id=proposal.channel_id,
        repository=proposal.repository,
        source_pr=proposal.pr,
        branch=branch,
        pr_title=proposal.pr_title,
        pr_body=proposal.pr_body,
        out=out,
    )


def open_policy_pr(
    *,
    runner: Runner,
    root: Path,
    read_client: Any,
    channel_id: str,
    repository: str,
    source_pr: int,
    branch: str,
    pr_title: str,
    pr_body: str,
    out: Callable[[str], None] = print,
) -> str:
    """Открыть policy-PR: ветка от main -> канал -> self-канал -> PR.

    Вызывающий гарантировал, что ветки/PR на неё ещё нет (dedupe или
    lifecycle закрыл старый PR и удалил ветку).  Сбой после push до создания
    PR удаляет ветку, чтобы следующий цикл не упирался в «ветка существует».
    """
    root = Path(root)
    runner.run(["git", "fetch", "origin", "main"], cwd=root, check=True)
    runner.run(["git", "checkout", "-B", branch, "origin/main"], cwd=root, check=True)
    pushed = False
    pr_created = False
    try:
        generator = _generator(read_client, root)
        # channel_id из proposal -- авторитетный id: для обычного кандидата
        # он совпадает с базовым <slug>-<pr>, для superseded (дрейф
        # allowed_paths у существующего enabled-канала того же PR) несёт
        # суффикс (<slug>-<pr>b). channel_gen.add без superseded_id отказал
        # бы по drift, поэтому передаём явный id.
        superseded_id = (
            channel_id
            if cg.is_superseded_channel_id(repository, source_pr, channel_id)
            else None
        )
        outcome = generator.add(
            repository, [source_pr], write=True, superseded_id=superseded_id
        )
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
                f"policy: auto-channel {channel_id} for "
                f"{repository}#{source_pr}",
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
                pr_title,
                "--body",
                pr_body,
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
        viewed_stdout = viewed.stdout or "{}"
        if len(viewed_stdout.encode("utf-8", "replace")) > cg.MAX_GH_JSON_BYTES:
            raise AutoChannelError(
                f"gh pr view: не JSON: output too large "
                f"(> {cg.MAX_GH_JSON_BYTES} bytes; fail-closed)"
            )
        try:
            created = json.loads(viewed_stdout)
        except (json.JSONDecodeError, RecursionError) as exc:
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
            pr_body.rstrip()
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
            f"opened {url or '#' + str(number)}: {channel_id} "
            f"+ self-channel {expected_last}"
        )
        return f"opened {url or '#' + str(number)}"
    except Exception:
        if pushed and not pr_created:
            # Ветку без PR не оставляем: следующий цикл не должен упираться в
            # «ветка существует». Сбой удаления не маскирует исходную ошибку.
            runner.run(["git", "push", "origin", "--delete", branch], cwd=root)
        raise


# ------------------------------------------------------------------ lifecycle
@dataclass(frozen=True)
class PauseDecision:
    """Итог pause-gate: run | paused | unknown."""

    state: str
    reason: str = ""


def pause_decision(value: str | None) -> PauseDecision:
    """HARNESS_PAUSED: только явный false разрешает запись.

    true -- штатная пауза (no-op без выхода из job'а); пусто/мусор --
    неизвестное состояние: fail-closed, как у merge-train/channel-cleanup.
    """
    text = str(value or "").strip().lower()
    if text == "false":
        return PauseDecision("run")
    if text == "true":
        return PauseDecision("paused", "HARNESS_PAUSED=true: auto-channel пропущен")
    return PauseDecision(
        "unknown",
        f"pause state неизвестен: HARNESS_PAUSED={value!r}; запись запрещена "
        "(fail-closed)",
    )


@dataclass
class LifecycleState:
    """Идемпотентность одного прогона: PR не обрабатывается дважды."""

    handled: set[int] = field(default_factory=set)
    updates: int = 0


def channel_from_title(title: str) -> str | None:
    """channel_id из title ``[auto-channel] <id>: ...`` (точный токен).

    Substring-сравнение запрещено: ``fah-shell-5`` -- префикс ``fah-shell-50``.
    """
    if not title.startswith(AUTO_CHANNEL_MARKER + " "):
        return None
    rest = title[len(AUTO_CHANNEL_MARKER) :].strip()
    token = rest.split(":", 1)[0].strip()
    if not CHANNEL_ID_RE.fullmatch(token):
        return None
    return token


def _pr_number(item: Mapping[str, Any]) -> int | None:
    number = item.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        return None
    return number


def _author_login(login: str) -> str:
    """Нормализация bot-login для сравнения.

    REST API отдаёт ``<app>[bot]``, а GraphQL (его использует
    ``gh pr list --json author``) -- голый ``<app>`` без суффикса. Сравнение
    обязано принимать обе формы, иначе lifecycle не узнаёт свои же PR.
    """
    value = login.removesuffix("[bot]")
    return value[len("app/") :] if value.startswith("app/") else value


def own_auto_pr(item: Mapping[str, Any]) -> bool:
    """Своя auto-channel PR: same-repo ветка auto/channel/*, settings bot, маркер.

    Чужие PR (fork, другой автор, другая ветка) lifecycle не трогает вообще:
    закрыть можно только собственный auto-канал.
    """
    head = str(item.get("headRefName") or "")
    if not head.startswith(AUTO_BRANCH_PREFIX):
        return False
    if bool(item.get("isCrossRepository")):
        return False
    owner = SELF_REPO.split("/", 1)[0]
    if str(((item.get("headRepositoryOwner") or {}).get("login")) or "") != owner:
        return False
    author = item.get("author")
    login = str(author.get("login") or "") if isinstance(author, dict) else ""
    if _author_login(login) != _author_login(GIT_IDENTITY_NAME):
        return False
    return channel_from_title(str(item.get("title") or "")) is not None


def auto_pr_groups(
    open_prs: Sequence[Mapping[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Свои auto-PR, сгруппированные по channel_id из title."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for raw in open_prs:
        if not isinstance(raw, dict) or not own_auto_pr(raw):
            continue
        channel = channel_from_title(str(raw.get("title") or ""))
        if channel is None:  # pragma: no cover - own_auto_pr уже проверил
            continue
        groups.setdefault(channel, []).append(raw)
    return groups


def _mergeability(item: Mapping[str, Any]) -> tuple[str, str]:
    return (
        str(item.get("mergeable") or "").upper(),
        str(item.get("mergeStateStatus") or "").upper(),
    )


def _pr_rank(item: Mapping[str, Any]) -> tuple[int, int]:
    """Лучший PR канала: сначала mergeable-чистый, потом свежий (номер)."""
    mergeable, status = _mergeability(item)
    clean = 1 if mergeable == "MERGEABLE" and status not in ("DIRTY", "BEHIND") else 0
    return clean, _pr_number(item) or 0


def needs_refresh(item: Mapping[str, Any]) -> bool:
    mergeable, status = _mergeability(item)
    return mergeable == "CONFLICTING" or status in ("DIRTY", "BEHIND")


def list_open_prs(runner: Runner, root: Path) -> list[dict[str, Any]]:
    """Все открытые PR этого репо (полный список, не дефолтные 30)."""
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
            OPEN_PR_FIELDS,
            "--limit",
            str(OPEN_PR_LIST_LIMIT),
        ],
        cwd=root,
        check=True,
    )
    stdout = listed.stdout or "[]"
    if len(stdout.encode("utf-8", "replace")) > cg.MAX_GH_JSON_BYTES:
        raise AutoChannelError(
            f"gh pr list: не JSON: output too large "
            f"(> {cg.MAX_GH_JSON_BYTES} bytes; fail-closed)"
        )
    try:
        data = json.loads(stdout)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise AutoChannelError(f"gh pr list: не JSON: {exc}") from exc
    if not isinstance(data, list):
        raise AutoChannelError("gh pr list: ожидался список PR")
    return [item for item in data if isinstance(item, dict)]


def _git(
    runner: Runner, root: Path, *args: str, check: bool = True
) -> CommandResult:
    return runner.run(["git", *args], cwd=root, check=check)


def _gh(runner: Runner, root: Path, *args: str) -> CommandResult:
    return runner.run(["gh", *args], cwd=root, check=True)


def _reset_to_remote(runner: Runner, root: Path, branch: str) -> None:
    _git(runner, root, "reset", "--hard", f"origin/{branch}", check=False)


def _comment_pr(runner: Runner, root: Path, number: int, body: str) -> None:
    _gh(
        runner, root, "pr", "comment", str(number), "--repo", SELF_REPO, "--body", body
    )


def _close_auto_pr(
    item: Mapping[str, Any],
    *,
    reason: str,
    runner: Runner,
    root: Path,
    out: Callable[[str], None],
) -> str:
    """Закрыть СВОЮ auto-PR с audit-комментарием и удалить её ветку."""
    number = _pr_number(item)
    head = str(item.get("headRefName") or "")
    if number is None:
        raise AutoChannelError(f"auto PR без номера: {item!r}")
    if not own_auto_pr(item):
        raise AutoChannelError(
            f"#{number}: не наша auto-channel PR -- закрытие запрещено"
        )
    comment = "\n".join(
        [
            LIFECYCLE_MARKER,
            f"Lifecycle auto-channel: закрываю #{number}.",
            "",
            f"- причина: {reason}",
            "- это наша auto-channel ветка (`auto/channel/*`, settings bot): "
            "закрытие с audit-комментарием, а не ручной PR;",
            "- если канал ещё нужен, merge-train предложит его снова, и "
            "auto-channel откроет свежий PR из актуального `main`.",
            "- секретов в этом комментарии нет.",
        ]
    )
    _comment_pr(runner, root, number, comment)
    _gh(runner, root, "pr", "close", str(number), "--repo", SELF_REPO)
    if head:
        deleted = _git(runner, root, "push", "origin", "--delete", head, check=False)
        if deleted.returncode != 0:
            out(
                f"#{number}: ветка {head} не удалена: "
                f"{(deleted.stderr or deleted.stdout).strip()[:200]}"
            )
    return f"#{number}: closed ({reason})"


_LIFECYCLE_SECTION_RE = re.compile(
    re.escape(LIFECYCLE_MARKER) + r".*?" + re.escape(LIFECYCLE_SECTION_END),
    re.S,
)


def with_lifecycle_section(body: str, note: str) -> str:
    """Заменить lifecycle-секцию тела PR (идемпотентно, без роста тела)."""
    cleaned = _LIFECYCLE_SECTION_RE.sub("", body or "").rstrip()
    section = "\n".join(
        [
            LIFECYCLE_MARKER,
            "## Lifecycle этого policy-PR",
            "",
            note.strip(),
            LIFECYCLE_SECTION_END,
        ]
    )
    return (cleaned + "\n\n" if cleaned else "") + section + "\n"


def review_path_note(head: str, number: int, head_sha: str) -> str:
    """Путь к ревью self-канала и честный остаток (fah-core#407)."""
    return "\n".join(
        [
            f"self-канал `fah-manage-settings-{number}` остаётся последним блоком: "
            f"`head_ref` = `{head}`, native `[test]`, allowed_paths = ровно "
            "policy-файлы; merger читает его с ветки через `policy_ref` "
            "(`merger_policy_ref`).",
            "",
            "Путь к ревью есть: dispatch `manual-dev-merge` с "
            f"`channel_id=fah-manage-settings-{number}`, "
            f"`expected_head_sha={head_sha}`, `policy_ref={head}`, "
            f"lane `{SELF_REPO}`.",
            "",
            "Остаток: merge-train диспатчит только каналы, уже записанные в "
            "`main`, поэтому автоматический dispatch self-канала из этой ветки "
            "пока не выполняется -- до отдельного диспетчера self-каналов нужен "
            "внешний dispatch оператором/merger-bot'ом.",
        ]
    )


def stale_source_reason(
    target: Mapping[str, Any] | None, *, read_client: Any, branch_suffix: str
) -> str:
    """Причина пересоздания: набор устарел/источник мёртв; '' -- актуален.

    Ошибка GitHub, кроме 404, -- не повод закрывать PR: пробрасываем
    AutoChannelError, следующий прогон повторит.
    """
    if target is None:
        return ""
    repository = str(target.get("repository") or "")
    number = target.get("pr")
    if (
        not mdm.REPO_RE.fullmatch(repository)
        or isinstance(number, bool)
        or not isinstance(number, int)
        or number <= 0
    ):
        return ""
    try:
        live = cg.get_pull(cg.ApiCache(read_client), repository, number)
    except GitHubError as exc:
        if exc.status == 404:
            return f"source PR {repository}#{number} не найден (404)"
        raise AutoChannelError(
            f"source PR {repository}#{number} не читается: HTTP {exc.status}"
        ) from exc
    if str(live.get("state") or "") != "open":
        return (
            f"source PR {repository}#{number} не open "
            f"({live.get('state') or 'missing'}): канал больше не нужен"
        )
    head = live.get("head") if isinstance(live.get("head"), dict) else {}
    live_ref = str(head.get("ref") or "")
    live_sha = str(head.get("sha") or "")
    recorded = str(target.get("head_ref") or "")
    if live_ref != recorded:
        return (
            f"набор устарел: head_ref source PR {live_ref!r} != policy {recorded!r}"
        )
    if (
        branch_suffix
        and mdm.SHA_RE.fullmatch(live_sha)
        and not live_sha.startswith(branch_suffix)
    ):
        return (
            f"набор устарел: source head SHA {live_sha[:12]} != ветка "
            f"{branch_suffix}"
        )
    return ""


def lifecycle_recreate_body(
    *,
    channel_id: str,
    repository: str,
    source_pr: int,
    old_pr: int,
    reason: str,
    base_sha: str,
) -> str:
    return "\n".join(
        [
            f"Авто-канал (T133(2)): policy-запись для {repository}#{source_pr}.",
            "",
            f"- канал: `{channel_id}`",
            f"- lifecycle: старый auto-channel PR #{old_pr} закрыт ({reason});",
            f"- этот PR открыт заново из свежего `main` @ "
            f"`{base_sha[:12] or 'unknown'}`.",
            "",
            "## Почему пересоздан",
            "",
            "Второй порядок deadlock (fah-core#407): merge-train не предлагает "
            "канал, пока он есть в открытой policy-PR, а dirty policy-PR никто "
            "не перебазирует -- канал не попадает в main никогда. Lifecycle "
            "обновляет ветку merge'ем main, а при неустранимом конфликте "
            "закрывает старый PR с audit-комментарием и открывает новый.",
            "",
            "## Self-канал",
            "",
            "Self-канал этого PR добавляется `channel_gen self` после создания "
            "PR: merger читает его с ветки через `policy_ref`, путь к ревью и "
            "остаток -- в audit-комментарии закрытого PR и в fah-core#407.",
        ]
    ) + "\n"


def recreate_auto_pr(
    item: Mapping[str, Any],
    *,
    channel_id: str,
    target: Mapping[str, Any] | None,
    reason: str,
    runner: Runner,
    root: Path,
    read_client: Any,
    out: Callable[[str], None],
) -> str:
    """Закрыть старый auto-PR (audit) и открыть новый из свежего main."""
    number = _pr_number(item)
    if number is None:
        raise AutoChannelError(f"auto PR без номера: {item!r}")
    _close_auto_pr(item, reason=reason, runner=runner, root=root, out=out)
    if target is None:
        return f"#{number}: closed; записи канала в ветке нет -- новый PR не открываю"
    repository = str(target.get("repository") or "")
    source_pr = target.get("pr")
    if (
        not mdm.REPO_RE.fullmatch(repository)
        or isinstance(source_pr, bool)
        or not isinstance(source_pr, int)
        or source_pr <= 0
    ):
        return f"#{number}: closed; запись канала битая -- новый PR не открываю"
    try:
        live = cg.get_pull(cg.ApiCache(read_client), repository, source_pr)
    except GitHubError as exc:
        return (
            f"#{number}: closed; source PR не читается (HTTP {exc.status}) -- "
            "новый PR не открываю"
        )
    head = live.get("head") if isinstance(live.get("head"), dict) else {}
    head_sha = str(head.get("sha") or "")
    if str(live.get("state") or "") != "open" or not mdm.SHA_RE.fullmatch(head_sha):
        return (
            f"#{number}: closed; source PR не open/без exact SHA -- "
            "новый PR не нужен"
        )
    branch = policy_branch(repository, source_pr, head_sha)
    base = _git(runner, root, "rev-parse", "origin/main").stdout.strip()
    title = f"{AUTO_CHANNEL_MARKER} {channel_id}: policy для {repository}#{source_pr}"
    body = lifecycle_recreate_body(
        channel_id=channel_id,
        repository=repository,
        source_pr=source_pr,
        old_pr=number,
        reason=reason,
        base_sha=base,
    )
    outcome = open_policy_pr(
        runner=runner,
        root=root,
        read_client=read_client,
        channel_id=channel_id,
        repository=repository,
        source_pr=source_pr,
        branch=branch,
        pr_title=title,
        pr_body=body,
        out=out,
    )
    return f"#{number}: recreated ({reason}) -> {outcome}"


def _push_branch_force(
    runner: Runner, root: Path, branch: str, expected: str
) -> None:
    """Force-push с ЯВНЫМ lease по exact SHA: чужой push не затирается.

    Неявный ``--force-with-lease`` доверяет локальному remote-tracking ref;
    явная форма фиксирует ожидаемый SHA в команде.  Нет exact SHA -- отказ.
    """
    if not mdm.SHA_RE.fullmatch(expected or ""):
        raise AutoChannelError(
            f"force-push {branch}: нет exact SHA ожидаемого head "
            f"({expected or 'missing'}); clobber запрещён"
        )
    _git(
        runner,
        root,
        "push",
        f"--force-with-lease={branch}:{expected}",
        "-u",
        "origin",
        branch,
    )


def _is_transient_refusal(detail: str) -> bool:
    """Отказ channel_gen из-за ещё не посчитанного mergeable source-PR.

    GitHub отдаёт ``mergeable=None`` / ``state=unknown`` транзиентно
    после push или merge main; такой отказ — не приговор каналу,
    следующий lifecycle-цикл повторит rebuild на свежем ответе."""
    return "mergeable=None" in detail or "state=unknown" in detail


def rebuild_auto_pr(
    item: Mapping[str, Any],
    *,
    channel_id: str,
    target: Mapping[str, Any] | None,
    reason: str,
    runner: Runner,
    root: Path,
    read_client: Any,
    out: Callable[[str], None],
) -> str:
    """Пересобрать ветку на свежем main in place (номер PR не меняется).

    main -- эталон: канал источника и self-канал переносятся заново
    ``channel_gen`` (комментарии/guard/счётчики по правилам генератора),
    затем --force-with-lease push с явным ожидаемым SHA.  Если канал больше
    нельзя перенести (уже покрыт main, head_ref занят, source PR мёртв), PR
    закрывается с audit-комментарием: вечная dirty-ветка не остаётся.
    """
    number = _pr_number(item)
    if number is None:
        raise AutoChannelError(f"auto PR без номера: {item!r}")
    head = str(item.get("headRefName") or "")
    if target is None:
        return recreate_auto_pr(
            item,
            channel_id=channel_id,
            target=target,
            reason=reason,
            runner=runner,
            root=root,
            read_client=read_client,
            out=out,
        )
    repository = str(target.get("repository") or "")
    source_pr = target.get("pr")
    if (
        not mdm.REPO_RE.fullmatch(repository)
        or isinstance(source_pr, bool)
        or not isinstance(source_pr, int)
        or source_pr <= 0
    ):
        return recreate_auto_pr(
            item,
            channel_id=channel_id,
            target=None,
            reason=reason,
            runner=runner,
            root=root,
            read_client=read_client,
            out=out,
        )
    _git(runner, root, "fetch", "origin", "main")
    _git(runner, root, "fetch", "origin", head)
    expected = _git(runner, root, "rev-parse", f"origin/{head}").stdout.strip()
    _git(runner, root, "checkout", "-B", head, "origin/main")
    outcome = _generator(read_client, root).add(
        repository,
        [source_pr],
        write=True,
        superseded_id=(
            channel_id
            if cg.is_superseded_channel_id(repository, source_pr, channel_id)
            else None
        ),
    )
    if outcome.refused:
        detail = next(
            (a.detail for a in outcome.actions if a.action == "refused"), ""
        )
        _reset_to_remote(runner, root, head)
        if _is_transient_refusal(detail):
            # GitHub ещё не посчитал mergeable состояния source-PR
            # (mergeable=None/unknown — транзиентно после push/merge).
            # Закрывать живой auto-PR из-за этого нельзя: следующий цикл
            # повторит rebuild на свежем ответе API (live-кейс #374).
            return (
                f"#{number}: skip -- channel_gen add refused transient "
                f"(mergeable unknown): {detail}; PR не тронут, повтор в следующем цикле"
            )
        _close_auto_pr(
            item,
            reason=f"{reason}; channel_gen add refused: {detail}",
            runner=runner,
            root=root,
            out=out,
        )
        return f"#{number}: closed (канал не переносится: {detail})"
    if not outcome.changed:
        _reset_to_remote(runner, root, head)
        _close_auto_pr(
            item,
            reason=f"{reason}; канал уже покрыт main",
            runner=runner,
            root=root,
            out=out,
        )
        return f"#{number}: closed (канал уже в main)"
    # Target-канал коммитится ДО self: channel_gen пишет только в чистое
    # дерево (post-write guard _apply_mutation), как в обычном apply-flow.
    _offline_gate(_generator(read_client, root))
    _git(runner, root, "add", *POLICY_FILES)
    _git(
        runner,
        root,
        "commit",
        "-m",
        f"{COMMIT_MARKER_REBUILD} #{number} on main (lifecycle)",
    )
    self_outcome = _generator(read_client, root).self_channel(
        number, update_branch=True, write=True
    )
    if self_outcome.refused:
        detail = next(
            (a.detail for a in self_outcome.actions if a.action == "refused"), ""
        )
        _reset_to_remote(runner, root, head)
        return f"#{number}: skip -- channel_gen self refused: {detail} (PR не тронут)"
    _offline_gate(_generator(read_client, root))
    if _git(runner, root, "status", "--porcelain").stdout.strip():
        _git(runner, root, "add", *POLICY_FILES)
        _git(
            runner,
            root,
            "commit",
            "-m",
            f"{COMMIT_MARKER_SELF_REBUILD} of #{number} (lifecycle rebuild)",
        )
    head_now = _git(runner, root, "rev-parse", "HEAD").stdout.strip()
    _push_branch_force(runner, root, head, expected)
    note = "\n".join(
        [
            f"Ветка пересобрана на свежем `main` (было: {reason}); "
            f"новый head `{head_now}`, force-push с lease по `{expected[:12]}`.",
            "",
            review_path_note(head, number, head_now),
        ]
    )
    _gh(
        runner,
        root,
        "pr",
        "edit",
        str(number),
        "--repo",
        SELF_REPO,
        "--body",
        with_lifecycle_section(str(item.get("body") or ""), note),
    )
    return f"#{number}: rebuilt on main ({reason})"


def refresh_auto_pr(
    item: Mapping[str, Any],
    *,
    channel_id: str,
    runner: Runner,
    root: Path,
    read_client: Any,
    out: Callable[[str], None],
) -> str:
    """Обновить одну dirty auto-PR: merge main -> self -> gate -> push.

    Конфликт merge или непроходимый offline gate -- детерминированная
    пересборка ветки на свежем main (тот же PR); чужие правки не угадываются.
    """
    number = _pr_number(item)
    if number is None:
        raise AutoChannelError(f"auto PR без номера: {item!r}")
    head = str(item.get("headRefName") or "")
    if not head.startswith(AUTO_BRANCH_PREFIX):
        raise AutoChannelError(f"#{number}: ветка {head!r} не auto/channel/*")
    branch_group = head.rsplit("-", 1)[0] + "-"
    suffix = head[len(branch_group) :] if head.startswith(branch_group) else ""
    if not re.fullmatch(r"[0-9a-f]{12}", suffix):
        suffix = ""
    _git(runner, root, "fetch", "origin", head)
    base = _git(runner, root, "rev-parse", f"origin/{head}").stdout.strip()
    _git(runner, root, "checkout", "-B", head, f"origin/{head}")
    manifest = cg.PolicyManifest(root / POLICY_FILES[0])
    raw = manifest.lenient_channels().get(channel_id)
    target = raw if isinstance(raw, dict) and raw.get("enabled") is True else None
    stale = stale_source_reason(
        target, read_client=read_client, branch_suffix=suffix
    )
    if stale:
        _reset_to_remote(runner, root, head)
        return recreate_auto_pr(
            item,
            channel_id=channel_id,
            target=target,
            reason=stale,
            runner=runner,
            root=root,
            read_client=read_client,
            out=out,
        )
    merged = _git(
        runner,
        root,
        "merge",
        "origin/main",
        "--no-edit",
        "-m",
        f"merge origin/main into {head} ({COMMIT_MARKER_MERGE_MAIN}",
        check=False,
    )
    if merged.returncode != 0:
        _git(runner, root, "merge", "--abort", check=False)
        _reset_to_remote(runner, root, head)
        return rebuild_auto_pr(
            item,
            channel_id=channel_id,
            target=target,
            reason="конфликт merge main в policy-файлах",
            runner=runner,
            root=root,
            read_client=read_client,
            out=out,
        )
    # Сначала offline strict gate по СМЕРЖЕННОМУ дереву: если merge дал
    # семантически битый манифест/guard (дубль канала, счётчики), это
    # неустранимо -- детерминированный путь recreate, а не вечный dirty PR.
    try:
        _offline_gate(_generator(read_client, root))
    except AutoChannelError as exc:
        _reset_to_remote(runner, root, head)
        return rebuild_auto_pr(
            item,
            channel_id=channel_id,
            target=target,
            reason=f"offline gate после merge main: {exc}",
            runner=runner,
            root=root,
            read_client=read_client,
            out=out,
        )
    self_outcome = _generator(read_client, root).self_channel(
        number, update_branch=True, write=True
    )
    if self_outcome.refused:
        detail = next(
            (a.detail for a in self_outcome.actions if a.action == "refused"), ""
        )
        _reset_to_remote(runner, root, head)
        return f"#{number}: skip -- channel_gen self refused: {detail} (PR не тронут)"
    try:
        _offline_gate(_generator(read_client, root))
    except AutoChannelError as exc:
        _reset_to_remote(runner, root, head)
        return rebuild_auto_pr(
            item,
            channel_id=channel_id,
            target=target,
            reason=f"self-канал: offline gate: {exc}",
            runner=runner,
            root=root,
            read_client=read_client,
            out=out,
        )
    if _git(runner, root, "status", "--porcelain").stdout.strip():
        _git(runner, root, "add", *POLICY_FILES)
        _git(
            runner,
            root,
            "commit",
            "-m",
            f"{COMMIT_MARKER_SELF_REBUILD} of #{number} (auto-channel lifecycle)",
        )
    head_now = _git(runner, root, "rev-parse", "HEAD").stdout.strip()
    if head_now == base:
        return f"#{number}: noop -- ветка уже содержит main"
    _git(runner, root, "push", "origin", head)
    note = "\n".join(
        [
            f"Ветка обновлена merge `origin/main`; новый head `{head_now}`.",
            "",
            review_path_note(head, number, head_now),
        ]
    )
    _gh(
        runner,
        root,
        "pr",
        "edit",
        str(number),
        "--repo",
        SELF_REPO,
        "--body",
        with_lifecycle_section(str(item.get("body") or ""), note),
    )
    return f"#{number}: updated (merge main -> {head_now[:12]})"


def _lifecycle_source_target(
    keeper: Mapping[str, Any],
) -> dict[str, Any]:
    """Координаты source-PR keeper'а из заголовка policy-PR.

    Title auto-PR строится train'ом как
    ``[auto-channel] <channel_id>: policy для <owner/repo>#<pr>``; та же
    фраза живёт в body. Парсится каноническая форма owner/name#N -- тот же
    заголовок, по которому работает дедуп. Нет координат -- пустой dict
    (гейт не блокирует: lifecycle продолжит stale/recreate-логику сама).
    """
    title = str(keeper.get("title") or "")
    match = re.search(
        r"policy для "
        r"([A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*)#(\d+)",
        title,
    )
    if match is None:
        body = str(keeper.get("body") or "")
        match = re.search(
            r"policy для "
            r"([A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*)#(\d+)",
            body,
        )
    if match is None:
        return {}
    return {
        "_source_repository": match.group(1),
        "_source_pr": int(match.group(2)),
        "_source_sha": str(keeper.get("headRefOid") or ""),
    }


def _review_fix_active_for_keeper(
    read_client: Any,
    source_target: Mapping[str, Any],
) -> tuple[bool, str]:
    """Активен ли review-fix прогон для source-PR этого policy-PR.

    Координаты source-PR (repo/pr/head) вычислены из body policy-PR без
    сети. Ledger живёт в исходном PR (repository#pr): читается
    merge_train.review_fix_ledger_state (read-only GET комментариев).
    Reader fail-closed: ошибка чтения = active (skip без rebuild/close).
    """
    repository = str(source_target.get("_source_repository") or "")
    pr = source_target.get("_source_pr")
    sha = str(source_target.get("_source_sha") or "")
    if (
        not repository
        or not mdm.REPO_RE.fullmatch(repository)
        or isinstance(pr, bool)
        or not isinstance(pr, int)
        or pr <= 0
        or not mdm.SHA_RE.fullmatch(sha)
    ):
        return False, ""
    policy = mdm.ChannelPolicy(
        channel_id=f"review-fix-guard-{pr}",
        enabled=True,
        repository=repository,
        base_ref="main",
        head_ref="",
        pr=pr,
        native_checks=(),
        issue=None,
        issue_repo=None,
        allowed_paths=None,
    )
    ledger = review_fix_ledger_state(read_client, policy, sha)
    return bool(ledger["active"]), str(ledger["reason"] or "")


def lifecycle_changed(reports: Sequence[str]) -> bool:
    """Были ли реальные изменения policy-PR в отчётах lifecycle.

    ``skip``/``noop``/``ERROR``/dry-run ``would ...`` -- не изменение.
    ``updated``/``rebuilt``/``recreated``/``closed`` -- изменение.
    Незнакомая строка про конкретный PR трактуется консервативно как
    изменение: лишний тик train безопасен (следующий цикл без изменений
    затухает), потеря пробуждения -- нет.
    """
    for report in reports:
        if _CHANGED_LIFECYCLE_RE.match(report):
            return True
        text = str(report or "")
        if "would " in text or ": skip " in text or ": noop " in text:
            continue
        if re.match(r"^#\d+: ERROR ", text):
            continue
        if re.match(r"^#\d+: ", text):
            return True
    return False


def apply_outcome_changed(outcome: str) -> bool:
    """apply_proposal: изменение -- только реально созданный policy-PR."""
    return str(outcome or "").startswith("opened ")


def dispatch_train(
    *,
    runner: Runner,
    root: Path,
    changed: bool,
    out: Callable[[str], None] = print,
) -> bool:
    """Heartbeat: разбудить merge-train после изменений auto-channel.

    Без изменений -- no-op (никакого POST). Ошибка dispatch'а не роняет
    прогон: применённые изменения уже в PR, следующий тик/событие подхватит.
    Токен -- App-токен runner'а (actions: write), в argv не попадает.
    """
    if not changed:
        out("heartbeat: изменений нет -- merge-train не диспатчится")
        return False
    result = runner.run(
        [
            "gh",
            "workflow",
            "run",
            TRAIN_WORKFLOW_FILE,
            "--repo",
            SELF_REPO,
            "--ref",
            TRAIN_HEARTBEAT_REF,
            "-f",
            "dry_run=false",
        ],
        cwd=root,
        check=False,
    )
    if result.returncode != 0:
        out(
            "heartbeat: WARNING dispatch merge-train не удался: "
            f"{((result.stderr or result.stdout) or '').strip()[:200]}"
        )
        return False
    out("heartbeat: merge-train разбужен (workflow_dispatch dry_run=false)")
    return True


def run_lifecycle(
    *,
    runner: Runner,
    root: Path,
    read_client: Any,
    pause_value: str | None,
    dry_run: bool = False,
    max_updates: int = LIFECYCLE_BUDGET,
    out: Callable[[str], None] = print,
) -> list[str]:
    """Один проход по открытым auto-channel PR: обновить/пересоздать/закрыть.

    Работает НЕ от proposals: merge-train блокирует канал, пока открыта
    policy-PR на него (PolicyDraftIndex), поэтому plan artifact для таких
    каналов пуст -- второй порядок deadlock fah-core#407.
    """
    root = Path(root)
    pause = pause_decision(pause_value)
    if pause.state == "unknown":
        raise AutoChannelError(pause.reason)
    if pause.state == "paused":
        out(pause.reason)
        return []
    open_prs = list_open_prs(runner, root)
    _git(runner, root, "fetch", "origin", "main")
    shown = _git(runner, root, "show", "origin/main:manual-dev-channels.yml")
    main_channels = cg.PolicyManifest.from_text(
        shown.stdout, root / POLICY_FILES[0]
    ).lenient_channels()
    groups = auto_pr_groups(open_prs)
    state = LifecycleState()
    reports: list[str] = []
    for channel_id in sorted(groups):
        ranked = sorted(groups[channel_id], key=_pr_rank, reverse=True)
        keeper = ranked[0]
        for duplicate in ranked[1:]:
            number = _pr_number(duplicate)
            if number is None or number in state.handled:
                continue
            state.handled.add(number)
            reason = (
                f"дубликат канала `{channel_id}`: оставлен "
                f"#{_pr_number(keeper)}"
            )
            if dry_run:
                reports.append(f"#{number}: would close duplicate of #{_pr_number(keeper)}")
                continue
            reports.append(
                _close_auto_pr(
                    duplicate, reason=reason, runner=runner, root=root, out=out
                )
            )
        number = _pr_number(keeper)
        if number is None or number in state.handled:
            continue
        base_ref = str(keeper.get("baseRefName") or "")
        if base_ref and base_ref != "main":
            reports.append(f"#{number}: skip -- base {base_ref!r} != main")
            continue
        if channel_id in main_channels:
            state.handled.add(number)
            reason = f"канал `{channel_id}` уже в main"
            if dry_run:
                reports.append(f"#{number}: would close -- {reason}")
                continue
            reports.append(
                _close_auto_pr(keeper, reason=reason, runner=runner, root=root, out=out)
            )
            continue
        mergeable, status = _mergeability(keeper)
        if mergeable == "UNKNOWN" or not mergeable:
            reports.append(f"#{number}: skip -- mergeability unknown")
            continue
        if not needs_refresh(keeper):
            reports.append(f"#{number}: skip -- fresh/clean ({mergeable}/{status or '-'})")
            continue
        # Review-fix ledger-гейт (гонка 26.12): активный review-fix прогон на
        # head исходного PR -- lifecycle не должен пересобирать/смержить
        # ветку policy-PR прямо сейчас: rebuild = force-push по ветке, на
        # которой идёт агентский прогон, а merge убивает его работу.
        # Reader fail-closed: ошибка чтения = active (skip, без rebuild/close).
        source_target = _lifecycle_source_target(keeper)
        ledger_active, ledger_reason = _review_fix_active_for_keeper(
            read_client, source_target
        )
        if ledger_active:
            reports.append(f"#{number}: skip -- {ledger_reason}")
            continue
        if state.updates >= max_updates:
            reports.append(
                f"#{number}: skip -- бюджет {max_updates} исчерпан (следующий прогон)"
            )
            continue
        state.handled.add(number)
        state.updates += 1
        if dry_run:
            reports.append(f"#{number}: would refresh ({mergeable}/{status or '-'})")
            continue
        try:
            reports.append(
                refresh_auto_pr(
                    keeper,
                    channel_id=channel_id,
                    runner=runner,
                    root=root,
                    read_client=read_client,
                    out=out,
                )
            )
        except (AutoChannelError, cg.ChannelGenError) as exc:
            reports.append(f"#{number}: ERROR {exc}")
    _git(runner, root, "checkout", "-f", "main", check=False)
    for report in reports:
        out(report)
    return reports


# ------------------------------------------------------------------------ main
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Применение auto-channel proposals merge-train'а и "
        "lifecycle открытых auto-channel policy-PR."
    )
    parser.add_argument(
        "command", choices=("extract", "apply", "apply-all", "lifecycle")
    )
    parser.add_argument("--plan", default="", help="merge-train-plan.json")
    parser.add_argument(
        "--channel-id", default="", help="apply: какой proposal применить"
    )
    parser.add_argument("--out", default="", help="extract: куда сохранить JSON")
    parser.add_argument(
        "--pause-value",
        default=None,
        help=f"{PAUSE_ENV} (vars репозитория); default -- env",
    )
    parser.add_argument(
        "--max-updates",
        type=int,
        default=LIFECYCLE_BUDGET,
        help="lifecycle: предел обновлений за прогон",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="lifecycle: только отчёт, без записи",
    )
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
    proposals: list[Proposal] = []
    if args.command != "lifecycle":
        if not args.plan:
            print(
                "auto_channel: --plan обязателен для этой команды", file=sys.stderr
            )
            return 2
        try:
            # --plan -- строго оператор-локальный доверенный вход (не из
            # checkout/registry/PR): symlink-follow допустим, размер --
            # кап писательского артефакта merge_train (MAX_ARTIFACT_BYTES,
            # 16 MiB), а не канала (4 MiB): план с ~800 decisions уже
            # превышает 4 MiB, и чтение падало fail-closed на живом пути
            # (live-кейс 31.12, auto-channel run 53020154904).
            plan_text = cg._read_bounded_text(
                Path(args.plan), max_bytes=MAX_ARTIFACT_BYTES, follow_symlinks=True
            )
            plan = json.loads(plan_text)
            proposals = extract_proposals(plan)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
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
    pause_value = (
        args.pause_value
        if args.pause_value is not None
        else os.environ.get(PAUSE_ENV)
    )
    pause = pause_decision(pause_value)
    if pause.state == "unknown":
        print(f"auto_channel: {pause.reason}", file=sys.stderr)
        return 2
    if pause.state == "paused":
        out(pause.reason)
        return 0
    _ensure_git_identity()
    if runner is None:
        write_token = os.environ.get("APP_TOKEN") or os.environ.get("GH_TOKEN") or ""
        runner = Runner({"GH_TOKEN": write_token} if write_token else {})
    if read_client is None:
        read_token = (
            os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
        )
        read_client = GitHub(token=read_token)
    if args.command == "lifecycle":
        try:
            reports = run_lifecycle(
                runner=runner,
                root=root_path,
                read_client=read_client,
                pause_value=pause_value,
                dry_run=args.dry_run,
                max_updates=args.max_updates,
                out=out,
            )
        except AutoChannelError as exc:
            print(f"auto_channel: {exc}", file=sys.stderr)
            return 2
        except (
            GitHubError,
            cg.ChannelGenError,
            mdm.ManualDevMergeError,
            RuntimeError,
        ) as exc:
            print(f"auto_channel: {exc}", file=sys.stderr)
            return 1
        if not args.dry_run and lifecycle_changed(reports):
            dispatch_train(runner=runner, root=root_path, changed=True, out=out)
        return 0
    failures = 0
    changed = False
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
        if apply_outcome_changed(outcome):
            changed = True
    if failures == 0 and changed:
        dispatch_train(runner=runner, root=root_path, changed=True, out=out)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
