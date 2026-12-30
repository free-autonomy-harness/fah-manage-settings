#!/usr/bin/env python3
"""Автоматический cleanup manual-dev каналов: policy-PR без ручного шага.

Владелец 2026-12-23: «дай возможность харнесу самому их отключать и чистить».

Контур ``manage / channel-cleanup`` (schedule + workflow_dispatch):

1. pause gate: ``HARNESS_PAUSED`` true -> no-op; не задан/неизвестен ->
   fail-closed отказ (ничего не пишется);
2. ``channel_gen cleanup`` dry-run: enabled-каналы на merged/closed PR
   (backlog-маркер и disabled audit-записи не трогаются, 404 = E-STALE-REPO,
   ошибка API не превращается в «мёртвый» канал);
3. нет целей -> no-op (пустой PR не создаётся);
4. открытый cleanup-PR с тем же набором каналов -> no-op (идемпотентность);
5. иначе ветка ``auto/channel-cleanup`` от свежего ``origin/main``:
   ``cleanup --write`` (манифест + guard exact-set), offline strict gate,
   commit/push, PR;
6. ``channel_gen self --pr N --write``: self-канал policy-PR (ровно два
   policy-файла, head_ref = ветка, native [test]) -> снова offline strict
   gate -> commit/push -> тело PR с audit-таблицей и machine-маркером.

Скрипт только создаёт/обновляет policy-PR: он не мержит и не диспатчит --
merge идёт обычным гейтом (meta-review + trusted merger по exact SHA).
Токены читаются из env, не печатаются и не попадают в argv.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import auto_channel as ac  # noqa: E402
import channel_gen as cg  # noqa: E402
import manual_dev_merge as mdm  # noqa: E402
from gh import GitHub, GitHubError  # noqa: E402

SELF_CHANNEL_PREFIX = "fah-manage-settings"
SELF_REPO = cg.SELF_REPO
# Self-канал policy-PR меняет ровно два файла (§3.5, I5).
POLICY_FILES = ac.POLICY_FILES
# Одна выделенная ветка автоматики: открытый PR на неё -- единственный
# cleanup-PR, второй параллельный не создаётся (идемпотентность по набору).
CLEANUP_BRANCH = "auto/channel-cleanup"
CLEANUP_MARKER = "[channel-cleanup]"
PAUSE_ENV = "HARNESS_PAUSED"
# Machine-маркер в теле PR: набор каналов последнего УСПЕШНОГО прогона.
# Пишется только финальным edit (после self-канала). Прогон, упавший раньше,
# маркера не оставляет -- следующий цикл видит PR незавершённым и
# пересобирает ветку, а не молчит как «тот же набор».
BODY_MARKER_RE = re.compile(r"<!-- channel-cleanup: (\{[^>]*?\}) -->")
# Тело PR GitHub ограничено 64 KiB символов (UTF-8 <= 256 KiB): больше —
# fail-closed до regex/JSON (маркер считается отсутствующим, как битый).
MAX_CLEANUP_BODY_BYTES = 256 * 1024
# Payload machine-маркера в теле PR (id каналов) заведомо меньше 64 KiB.
MAX_CLEANUP_MARKER_BYTES = 64 * 1024
# Вывод ``gh pr list --json ... --limit OPEN_PR_LIST_LIMIT`` включает тела PR:
# 1000 * 64 KiB = 64 МиБ с запасом (см. cg.MAX_GH_JSON_BYTES).
MAX_CLEANUP_GH_JSON_BYTES = cg.MAX_GH_JSON_BYTES
# Audit-таблица в теле PR: не тащить в неё живые каналы (их сотни).
TABLE_ACTIONS = ("disable", "backlog", "error")


class ChannelCleanupError(RuntimeError):
    """Fail-closed отказ автоматического cleanup-контура."""


@dataclass(frozen=True)
class PauseDecision:
    """Итог pause-gate: run | paused | unknown."""

    state: str
    reason: str = ""


@dataclass
class CleanupRun:
    """Итог одного прогона: статус, PR (если есть) и данные аудита."""

    status: str  # noop | dry-run | opened | updated
    reason: str = ""
    pr: int | None = None
    channels: tuple[str, ...] = ()
    actions: list[cg.MutateAction] = field(default_factory=list)
    findings: list[cg.Finding] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "pr": self.pr,
            "channels": list(self.channels),
            "actions": [asdict(action) for action in self.actions],
            "findings": [finding.as_json() for finding in self.findings],
        }


# ------------------------------------------------------------------ pause gate
def pause_decision(value: str | None) -> PauseDecision:
    """HARNESS_PAUSED: только явный false разрешает запись.

    true -- штатная пауза (no-op без выхода из job'а); пусто/мусор --
    неизвестное состояние: fail-closed отказ, как у merge-train (лучше
    красный прогон, чем запись при неизвестной паузе).
    """
    text = str(value or "").strip().lower()
    if text == "false":
        return PauseDecision("run")
    if text == "true":
        return PauseDecision("paused", "HARNESS_PAUSED=true: cleanup пропущен")
    return PauseDecision(
        "unknown",
        f"pause state неизвестен: HARNESS_PAUSED={value!r}; cleanup запрещён "
        "(fail-closed)",
    )


# ------------------------------------------------------------------- audit/PR
def disable_targets(outcome: cg.CleanupOutcome) -> list[str]:
    """Каналы, которые cleanup выключит: только действие disable."""
    return sorted(
        {action.channel for action in outcome.actions if action.action == "disable"}
    )


def _cell(value: str) -> str:
    """Безопасная markdown-ячейка: без переводов строк и сырых ``|``."""
    return " ".join(str(value).split()).replace("|", "\\|")


def audit_table(outcome: cg.CleanupOutcome) -> str:
    """Таблица действий cleanup (disable/backlog/error) для тела PR."""
    lines = ["| Channel | PR | Action | Detail |", "|---|---|---|---|"]
    for action in outcome.actions:
        if action.action not in TABLE_ACTIONS:
            continue
        lines.append(
            f"| `{_cell(action.channel)}` | `{_cell(action.repo)}#{action.pr}` "
            f"| {action.action} | {_cell(action.detail)} |"
        )
    return "\n".join(lines)


def findings_table(outcome: cg.CleanupOutcome) -> str:
    """Таблица находок cleanup (E-STALE-REPO/W-BACKLOG/...); пусто -> ''."""
    if not outcome.findings:
        return ""
    lines = ["| Code | Channel | Detail |", "|---|---|---|"]
    for finding in outcome.findings:
        lines.append(
            f"| {finding.code} | `{_cell(finding.channel)}` "
            f"| {_cell(finding.detail)} |"
        )
    return "\n".join(lines)


def body_marker(channels: Sequence[str]) -> str:
    """Machine-маркер набора каналов (по нему решается no-op)."""
    payload = json.dumps(
        {"channels": sorted(channels)}, ensure_ascii=False, separators=(",", ":")
    )
    return f"<!-- channel-cleanup: {payload} -->"


def recorded_channels(body: str | None) -> set[str] | None:
    """Набор каналов из маркера тела PR; None -- маркера нет/он битый."""
    text = body or ""
    if len(text.encode("utf-8", "replace")) > MAX_CLEANUP_BODY_BYTES:
        return None
    match = BODY_MARKER_RE.search(text)
    if match is None:
        return None
    payload = match.group(1)
    if len(payload.encode("utf-8", "replace")) > MAX_CLEANUP_MARKER_BYTES:
        return None
    try:
        data = json.loads(payload)
    except (json.JSONDecodeError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    channels = data.get("channels")
    if not isinstance(channels, list) or not all(
        isinstance(item, str) for item in channels
    ):
        return None
    return set(channels)


def render_pr_body(
    *,
    outcome: cg.CleanupOutcome,
    channels: Sequence[str],
    base_sha: str,
    self_channel: str | None,
    marker: bool,
) -> str:
    """Тело policy-PR: owner-запрос, audit-таблица, гейты и (финал) маркер.

    ``channels`` -- фактически записанный набор (written), не dry-run:
    иначе маркер при гонке завышен и следующий прогон делает лишний
    force-push.
    """
    targets = sorted(channels)
    sections = [
        "## Автоматическая чистка мёртвых manual-dev каналов",
        "",
        "Owner 2026-12-23: «дай возможность харнесу самому их отключать "
        "и чистить».",
        "",
        "Создано `manage / channel-cleanup` (`scripts/channel_cleanup.py`). "
        f"База: `main` @ `{base_sha or 'unknown'}`. "
        f"Каналов к выключению: **{len(targets)}**.",
        "",
        "Guard-условия: каналы живых open PR не выключаются; disabled "
        "audit-записи не удаляются; backlog-маркер `enabled-on-merged` "
        "уважается; 404 по PR остаётся `E-STALE-REPO`, а ошибка API -- "
        "отказом, не «мёртвым» каналом.",
        "",
        audit_table(outcome),
    ]
    findings = findings_table(outcome)
    if findings:
        sections.extend(["", "### Находки (каналы не тронуты)", "", findings])
    sections.extend(
        [
            "",
            "### Exact-set и гейты",
            "",
            "- `enabled`-литерал guard-теста, точечные `assertTrue`/"
            "`assertFalse` и enabled-sum пересчитаны `channel_gen cleanup "
            "--write`; `len(POLICIES)` не меняется (записи не удаляются).",
            "- После записи: `channel_gen check --offline --strict` "
            "(offline gate).",
            "- `channel_gen cleanup` повторно проверяет live-состояние "
            "целевых PR перед записью (TOCTOU) и откатывает файлы при любой "
            "ошибке валидации.",
        ]
    )
    if self_channel:
        sections.extend(
            [
                f"- self-канал этого policy-PR: `{self_channel}` -- последний "
                "блок манифеста, `head_ref` = ветка PR, "
                "`native_checks: [test]`, `allowed_paths` ровно "
                "`manual-dev-channels.yml` + `tests/test_manual_dev_merge.py` "
                "(форма `_new_self_channel_shape_problems`).",
            ]
        )
    sections.extend(
        [
            "- Этот workflow не мержит и не диспатчит: PR идёт обычным путём "
            "(независимый meta-review + merge-train/trusted merger по exact "
            "SHA).",
        ]
    )
    if marker:
        sections.extend(["", body_marker(targets)])
    return "\n".join(sections) + "\n"


# ------------------------------------------------------------------ gh helpers
def list_open_prs(runner: ac.Runner, root: Path) -> list[dict[str, Any]]:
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
            "number,title,headRefName,headRepositoryOwner,isCrossRepository,body",
            "--limit",
            str(ac.OPEN_PR_LIST_LIMIT),
        ],
        cwd=root,
        check=True,
    )
    stdout = listed.stdout or "[]"
    if len(stdout.encode("utf-8", "replace")) > MAX_CLEANUP_GH_JSON_BYTES:
        raise ChannelCleanupError(
            f"gh pr list: не JSON: output too large "
            f"(> {MAX_CLEANUP_GH_JSON_BYTES} bytes; fail-closed)"
        )
    try:
        data = json.loads(stdout)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ChannelCleanupError(f"gh pr list: не JSON: {exc}") from exc
    if not isinstance(data, list):
        raise ChannelCleanupError("gh pr list: ожидался список PR")
    return [item for item in data if isinstance(item, dict)]


def find_cleanup_pr(
    open_prs: Sequence[dict[str, Any]],
) -> dict[str, Any] | None:
    """Открытый cleanup-PR автоматики на выделенной ветке.

    Только PR из НАШЕГО репо: fork-PR с той же веткой и тем же маркером в
    title -- чужой head, его нельзя принимать за PR автоматики (и тем более
    редактировать).  Same-repo PR на этой ветке без маркера -- отказ.
    """
    owner = SELF_REPO.split("/", 1)[0]
    for item in open_prs:
        if str(item.get("headRefName") or "") != CLEANUP_BRANCH:
            continue
        if bool(item.get("isCrossRepository")):
            continue
        head_owner = str(
            ((item.get("headRepositoryOwner") or {}).get("login")) or ""
        )
        if head_owner != owner:
            continue
        if not str(item.get("title") or "").startswith(CLEANUP_MARKER):
            raise ChannelCleanupError(
                f"ветка {CLEANUP_BRANCH!r} занята PR #{item.get('number')} без "
                f"маркера {CLEANUP_MARKER!r}: ручное решение, ничего не меняю"
            )
        return item
    return None


def _git(
    runner: ac.Runner, root: Path, *args: str, check: bool = True
) -> ac.CommandResult:
    return runner.run(["git", *args], cwd=root, check=check)


def _gh(runner: ac.Runner, root: Path, *args: str) -> ac.CommandResult:
    return runner.run(["gh", *args], cwd=root, check=True)


def _push_branch(
    runner: ac.Runner, root: Path, branch: str, *, force: bool
) -> None:
    """Push ветки; force -- только с ЯВНЫМ lease по tracking-ref.

    Неявный ``--force-with-lease`` молча доверяет локальному
    remote-tracking ref; явная форма фиксирует ожидаемый SHA в самой
    команде, и устаревшее локальное представление не может затереть чужой
    push (git отклонит «stale info»).  Нет exact SHA tracking-ref --
    отказ, а не push без lease.
    """
    if not force:
        _git(runner, root, "push", "-u", "origin", branch)
        return
    resolved = _git(
        runner,
        root,
        "rev-parse",
        "--verify",
        "--quiet",
        f"refs/remotes/origin/{branch}",
        check=False,
    )
    expected = resolved.stdout.strip() if resolved.returncode == 0 else ""
    if not mdm.SHA_RE.fullmatch(expected):
        raise ChannelCleanupError(
            f"force-push {branch}: нет exact SHA локального tracking-ref "
            f"(origin/{branch}={expected or 'missing'}); clobber запрещён"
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


def _offline_gate(read_client: Any, root: Path) -> None:
    """Strict offline check: манифест и guard согласованы после записи."""
    ac._offline_gate(ac._generator(read_client, root))


# -------------------------------------------------------------------- the run
def run_cleanup(
    *,
    runner: ac.Runner,
    root: Path,
    read_client: Any,
    pause_value: str | None,
    dry_run: bool = False,
    out: Callable[[str], None] = print,
) -> CleanupRun:
    """Один цикл: pause -> dry-run -> (no-op | policy-PR с self-каналом)."""
    root = Path(root)
    pause = pause_decision(pause_value)
    if pause.state == "unknown":
        raise ChannelCleanupError(pause.reason)
    if pause.state == "paused":
        out(pause.reason)
        return CleanupRun("noop", pause.reason)

    generator = ac._generator(read_client, root)
    outcome = generator.cleanup(write=False)
    targets = disable_targets(outcome)
    if not targets:
        reason = "нечего чистить: нет enabled-каналов на merged/closed PR"
        out(reason)
        return CleanupRun(
            "noop", reason, actions=outcome.actions, findings=outcome.findings
        )
    if dry_run:
        reason = f"dry-run: {len(targets)} канал(ов) к выключению"
        out(reason)
        out(audit_table(outcome))
        findings = findings_table(outcome)
        if findings:
            out(findings)
        return CleanupRun(
            "dry-run",
            reason,
            channels=tuple(targets),
            actions=outcome.actions,
            findings=outcome.findings,
        )

    existing = find_cleanup_pr(list_open_prs(runner, root))
    if existing is not None and recorded_channels(existing.get("body")) == set(
        targets
    ):
        reason = (
            f"cleanup PR #{existing.get('number')} уже открыт с тем же набором "
            f"({len(targets)}); no-op"
        )
        out(reason)
        return CleanupRun(
            "noop", reason, pr=int(existing["number"]), channels=tuple(targets)
        )

    if existing is not None:
        # Ветка перезаписывается (force-with-lease): PR автоматики, история
        # ревью не переписывается, а новый head SHA снимает cached reject.
        _git(runner, root, "fetch", "origin", CLEANUP_BRANCH)
    _git(runner, root, "fetch", "origin", "main")
    base_sha = _git(runner, root, "rev-parse", "origin/main").stdout.strip()
    if existing is None:
        remote = _git(runner, root, "ls-remote", "--heads", "origin", CLEANUP_BRANCH)
        if remote.stdout.strip():
            reason = (
                f"ветка {CLEANUP_BRANCH} уже существует без PR: ручное "
                "решение, ничего не меняю"
            )
            out(reason)
            return CleanupRun("noop", reason)
    _git(runner, root, "checkout", "-B", CLEANUP_BRANCH, "origin/main")

    # Тот же ApiCache, что у dry-run: основной проход не повторяет GET'ы,
    # а TOCTOU-перепроверка целевых PR внутри cleanup всё равно свежая.
    written = generator.cleanup(write=True)
    if not written.changed:
        reason = "после checkout свежего main чистить нечего (идемпотентность)"
        out(reason)
        return CleanupRun(
            "noop", reason, actions=written.actions, findings=written.findings
        )
    _offline_gate(read_client, root)
    # Фактически записанный набор, а не dry-run: origin/main мог уже содержать
    # часть disable'ей (гонка), и завышенный title/marker вызвал бы лишний
    # force-push следующим прогоном.
    written_targets = disable_targets(written)
    if not written_targets:  # pragma: no cover - changed=True это исключает
        raise ChannelCleanupError(
            "cleanup записал изменения, но не вернул disable-действий; отказ"
        )

    title = f"{CLEANUP_MARKER} disable {len(written_targets)} dead channel(s)"
    initial_body = render_pr_body(
        outcome=written,
        channels=written_targets,
        base_sha=base_sha,
        self_channel=None,
        marker=False,
    )
    pushed = False
    pr_created = False
    number: int | None = int(existing["number"]) if existing is not None else None
    try:
        _git(runner, root, "add", *POLICY_FILES)
        _git(
            runner,
            root,
            "commit",
            "-m",
            f"policy: auto cleanup {len(written_targets)} merged/closed channels",
        )
        if existing is None:
            _push_branch(runner, root, CLEANUP_BRANCH, force=False)
        else:
            # -u внутри _push_branch обязателен: checkout -B от origin/main
            # выставил upstream origin/main, и голый `git push` в self-шаге
            # упал бы на нём.
            _push_branch(runner, root, CLEANUP_BRANCH, force=True)
        pushed = True
        if existing is None:
            _gh(
                runner,
                root,
                "pr",
                "create",
                "--repo",
                SELF_REPO,
                "--base",
                "main",
                "--head",
                CLEANUP_BRANCH,
                "--title",
                title,
                "--body",
                initial_body,
            )
            viewed = _gh(
                runner,
                root,
                "pr",
                "view",
                CLEANUP_BRANCH,
                "--repo",
                SELF_REPO,
                "--json",
                "number,url",
            )
            viewed_stdout = viewed.stdout or "{}"
            if len(viewed_stdout.encode("utf-8", "replace")) > MAX_CLEANUP_GH_JSON_BYTES:
                raise ChannelCleanupError(
                    f"gh pr view: не JSON: output too large "
                    f"(> {MAX_CLEANUP_GH_JSON_BYTES} bytes; fail-closed)"
                )
            try:
                created = json.loads(viewed_stdout)
            except (json.JSONDecodeError, RecursionError) as exc:
                raise ChannelCleanupError(f"gh pr view: не JSON: {exc}") from exc
            number = created.get("number") if isinstance(created, dict) else None
            if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
                raise ChannelCleanupError(f"gh pr view: нет номера PR: {created!r}")
            pr_created = True
        else:
            _gh(
                runner, root, "pr", "edit", str(number), "--repo", SELF_REPO,
                "--title", title,
            )

        self_generator = ac._generator(read_client, root)
        self_outcome = self_generator.self_channel(number, write=True)
        if self_outcome.refused:
            detail = next(
                (
                    action.detail
                    for action in self_outcome.actions
                    if action.action == "refused"
                ),
                "",
            )
            raise ChannelCleanupError(f"channel_gen self refused: {detail}")
        if self_outcome.changed:
            _offline_gate(read_client, root)
            _git(runner, root, "add", *POLICY_FILES)
            _git(
                runner,
                root,
                "commit",
                "-m",
                f"policy: self-channel for PR #{number} (channel_gen self)",
            )
            _git(runner, root, "push")
        final_body = render_pr_body(
            outcome=written,
            channels=written_targets,
            base_sha=base_sha,
            self_channel=f"{SELF_CHANNEL_PREFIX}-{number}",
            marker=True,
        )
        _gh(
            runner, root, "pr", "edit", str(number), "--repo", SELF_REPO,
            "--body", final_body,
        )
    except Exception:
        if pushed and not pr_created and existing is None:
            # Ветку без PR не оставляем: следующий цикл не должен упираться
            # в «ветка существует». Сбой удаления не маскирует исходную ошибку.
            _git(
                runner, root, "push", "origin", "--delete", CLEANUP_BRANCH,
                check=False,
            )
        raise
    status = "updated" if existing is not None else "opened"
    reason = f"{status} cleanup PR #{number} ({len(written_targets)} канал(ов))"
    out(reason)
    return CleanupRun(
        status,
        reason,
        pr=number,
        channels=tuple(written_targets),
        actions=written.actions,
        findings=written.findings,
    )


# ----------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Автоматический cleanup manual-dev каналов: policy-PR "
        "с self-каналом, без merge/dispatch."
    )
    parser.add_argument("command", choices=("run",))
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="только аудит (default для workflow_dispatch); без записи",
    )
    parser.add_argument("--json", action="store_true", help="машиночитаемый итог")
    return parser


def main(
    argv: list[str] | None = None,
    *,
    runner: ac.Runner | None = None,
    read_client: Any = None,
    root: Path | str | None = None,
    out: Callable[[str], None] = print,
) -> int:
    args = build_parser().parse_args(argv)
    root_path = Path(root or os.getcwd())
    try:
        if runner is None:
            write_token = os.environ.get("APP_TOKEN") or os.environ.get("GH_TOKEN") or ""
            runner = ac.Runner({"GH_TOKEN": write_token} if write_token else {})
        if read_client is None:
            read_token = (
                os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
            )
            read_client = GitHub(token=read_token)
        ac._ensure_git_identity()
        result = run_cleanup(
            runner=runner,
            root=root_path,
            read_client=read_client,
            pause_value=os.environ.get(PAUSE_ENV),
            dry_run=args.dry_run,
            out=out,
        )
    except ChannelCleanupError as exc:
        print(f"channel_cleanup: {exc}", file=sys.stderr)
        return 2
    except (
        GitHubError,
        cg.ChannelGenError,
        mdm.ManualDevMergeError,
        ac.AutoChannelError,
    ) as exc:
        print(f"channel_cleanup: {exc}", file=sys.stderr)
        return 1
    except RuntimeError as exc:
        # gh.py: network error / invalid JSON -- операционная ошибка, не traceback.
        print(f"channel_cleanup: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result.as_dict(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
