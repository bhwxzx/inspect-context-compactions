#!/usr/bin/env python3
"""Optional workspace handoff for Codex. Only the bundled inspector reads rollouts."""

from __future__ import annotations

import argparse
import json
import os
import re
import runpy
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from functools import wraps
from pathlib import Path

INSPECTOR = Path(__file__).resolve().with_name("inspect_context_compactions.py")
THRESHOLD = 5
STATE = "compaction-state.md"
HANDOFF = "SESSION_HANDOFF.md"
PROMPT = "NEW_SESSION_PROMPT.md"
POLICY = re.compile(
    r"inspect[-_]context[-_]compactions\b|sync_compaction_state\.py\b|compaction-state\.md\b|"
    r"session_handoff\.md\b|new_session_prompt\.md\b|"
    r"context[- ]compactions?\b.{0,96}\bhand[-_ ]?off\b|"
    r"上下文压缩.{0,32}(?:交接|检查)|压缩\s*[0-9一二三四五六七八九十]+\s*次.{0,32}交接",
    re.IGNORECASE,
)


def policy_text(path: Path) -> str:
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise ValueError("non_file_policy")
        return path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return ""


def project_policy(root: Path) -> Path | None:
    """A project policy owns both stages. Never inspect or write on its behalf."""
    home = Path.home()
    default_home = home / ".codex"
    user_config = {default_home, Path(os.environ.get("CODEX_HOME") or default_home).resolve()}
    start = root.resolve()
    for base in (start, *start.parents):
        if base == home or base in user_config:
            break
        for filename in ("AGENTS.override.md", "AGENTS.md"):
            path = base / filename
            text = policy_text(path)
            if text.strip():
                if POLICY.search(text):
                    return path
                break
        if (base / ".codex") not in user_config:
            for filename in ("hooks.json", "config.toml"):
                path = base / ".codex" / filename
                text = policy_text(path)
                if text and POLICY.search(text):
                    try:
                        config = json.loads(text) if filename.endswith(".json") else tomllib.loads(text)
                    except ValueError:
                        # A broken project hook must not enable a second writer.
                        return path
                    hooks = config.get("hooks", {}) if isinstance(config, dict) else {}
                    if POLICY.search(json.dumps(hooks, ensure_ascii=False)):
                        return path
        # A skill installed as a Git submodule still belongs to the project
        # that owns .agents/skills. Other nested Git repositories are separate.
        embedded_skill = (
            base.parent.name.casefold() == "skills"
            and base.parent.parent.name.casefold() in {".agents", ".codex"}
        )
        if (base / ".git").exists() and not embedded_skill:
            break
    return None


def safe(path: Path) -> Path:
    # lstat also catches Windows junctions on Python versions before isjunction().
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return path
    if stat.S_ISLNK(entry.st_mode) or (
        getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("link_or_junction")
    return path


def retry_sharing(func):
    """Retry transient Windows sharing violations without changing file or owner."""

    @wraps(func)
    def checked(*args, **kwargs):
        for attempt in range(5):
            try:
                return func(*args, **kwargs)
            except PermissionError as exc:
                # Python's open() can report EACCES without the Windows error code.
                if (
                    os.name != "nt" or attempt == 4
                    or getattr(exc, "winerror", None) not in (None, 5, 32)
                ):
                    raise
                time.sleep(0.01 * 2**attempt)
    return checked


@retry_sharing
def owned(path: Path, marker: str) -> bool:
    if not safe(path).is_file():
        return False
    with path.open("rb") as f:
        return f.readline(256).rstrip() == marker.encode("ascii")


@retry_sharing
def save(path: Path, marker: str, content: str, *, update: bool) -> bool:
    text = marker + "\n\n" + content.strip() + "\n"
    if safe(path).exists():
        if not owned(path, marker) or path.stat().st_nlink != 1:
            raise FileExistsError("existing_file_not_owned")
        if not update:
            return False
    out = tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=".codex-handoff-", delete=False,
        mode="w", newline="\n", encoding="utf-8",
    )
    temp = Path(out.name)
    try:
        with out:
            out.write(text)
        # Publish the complete ownership marker atomically. A racing call from
        # the same thread must never mistake an empty file for a different owner.
        if not path.exists():
            try:
                if os.name == "nt":
                    os.rename(temp, path)  # Windows refuses to replace a destination.
                else:
                    os.link(temp, path)
                return True
            except FileExistsError:
                pass
        if not owned(path, marker) or path.stat().st_nlink != 1:
            raise FileExistsError("owner_changed")
        if not update:
            return False
        os.replace(temp, path)
        return True
    finally:
        temp.unlink(missing_ok=True)


def location(
    root: Path, tid: str, marker: str, state_text: str | None
) -> tuple[Path, Path, Path]:
    # The first thread claims the default location via exclusive creation.
    meta = safe(root / ".session")
    threads = safe(meta / "threads")
    separate = safe(threads / tid)
    candidates = [(meta / STATE, root), (separate / STATE, separate)]
    if owned(separate / STATE, marker):
        candidates.reverse()
    for state, dest in candidates:
        try:
            if any(
                os.path.lexists(p) and not owned(p, marker)
                for p in (state, dest / HANDOFF, dest / PROMPT)
            ):
                continue
            if state_text is not None:
                state.parent.mkdir(parents=True, exist_ok=True)
                save(state, marker, state_text, update=True)
            if owned(state, marker):
                return state, dest / HANDOFF, dest / PROMPT
        except FileExistsError:
            continue
    raise ValueError("no_owned_location")


def inspect_thread(tid: str) -> dict:
    raw = subprocess.check_output(
        [sys.executable, "-I", "-B", "-X", "utf8", str(INSPECTOR),
         "--thread-id", tid, "--threshold", str(THRESHOLD)],
        stderr=subprocess.DEVNULL,
    )
    return json.loads(raw)


def state_markdown(report: dict) -> str:
    latest = (report["window_numbers"] or ["—"])[-1]
    stamp = (report["compaction_timestamps"] or [None])[-1]
    # A timestamp from a rollout must never inject other rows into the state.
    if not isinstance(stamp, str) or not re.fullmatch(r"[0-9TtZz:+. -]{1,64}", stamp):
        stamp = "—"
    return f"""# 上下文压缩状态

| 项目 | 核验结果 |
| --- | --- |
| 当前线程 | {report['thread_id']} |
| 核验时间（UTC） | {report['checked_at']} |
| 核验状态 | available |
| 已压缩次数 | {report['compaction_count']} |
| 最近窗口编号 | {latest} |
| 最近压缩时间 | {stamp} |
| 交接阈值 | {report['threshold']} |
| 已达阈值 | {str(report['threshold_reached']).lower()} |"""


@retry_sharing
def check_state(state: Path, tid: str) -> None:
    """Check the receipt from the preceding sync without recounting the rollout."""
    rows = safe(state).read_text(encoding="utf-8").splitlines()
    required = {
        f"| 当前线程 | {tid} |", "| 核验状态 | available |",
        f"| 交接阈值 | {THRESHOLD} |", "| 已达阈值 | true |",
    }
    counts = [int(m[1]) for row in rows
              if (m := re.fullmatch(r"\| 已压缩次数 \| ([0-9]{1,12}) \|", row))]
    if not required.issubset(rows) or len(counts) != 1 or counts[0] < THRESHOLD:
        raise ValueError("threshold_not_reached")


def run(root: Path, tid: str, finish: bool = False) -> dict:
    policy = project_policy(root)
    if policy is not None:
        return {"status": "skipped", "reason": "project_managed",
                "policy_path": str(policy), "needs_handoff": False, "written": False}
    if (
        not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", tid)
        or re.fullmatch(r"CON|PRN|AUX|NUL|(?:COM|LPT)[0-9]", tid, re.I)
    ):
        raise ValueError("missing_or_invalid_thread_id")
    marker = f"<!-- codex-handoff thread={tid} -->"
    state_text = None
    if not finish:
        report = inspect_thread(tid)
        if report["status"] != "available":
            return {"status": report["status"], "errors": report["errors"],
                    "needs_handoff": False, "written": False}
        if report["thread_id"] != tid:
            raise ValueError("different_thread")
        state_text = state_markdown(report)

    state, handoff, prompt = location(root, tid, marker, state_text)
    result = {"state_path": str(state), "handoff_path": str(handoff),
              "prompt_path": str(prompt)}
    complete = owned(handoff, marker) and owned(prompt, marker)
    if not finish:
        return dict(result, status="available", compaction_count=report["compaction_count"],
                    threshold=report["threshold"], threshold_reached=report["threshold_reached"],
                    needs_handoff=report["threshold_reached"] and not complete)
    if complete:
        return dict(result, status="already_saved", needs_handoff=False, written=False)
    check_state(state, tid)
    body = sys.stdin.buffer.read().decode("utf-8-sig").strip()
    if not body:
        raise ValueError("empty_handoff")
    summary = f"# 会话交接\n\n工作目录 `{root}`\n\n{body}"
    start = f"""请先读取 `{handoff}`，再核对工作目录 `{root}` 的项目规则、相关文件和最新改动。
沿用已确认的决定和约束，保留用户修改，跳过已完成事项，从交接文档中优先级最高的待办继续。
如果没有待办，请等待新任务。独立核验新线程的压缩次数，不继承旧计数。"""
    wrote_handoff = save(handoff, marker, summary, update=False)
    wrote_prompt = save(prompt, marker, start, update=False)
    changed = wrote_handoff or wrote_prompt
    return dict(result, status="handoff_saved" if changed else "already_saved",
                needs_handoff=False, written=changed)


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--handoff", action="store_true",
                     help="Save a UTF-8 summary from stdin after a verified threshold crossing.")
    cli.add_argument("--cleanup-deleted", action="store_true",
                     help="Opt in to guarded Windows projectless workspace recycling on sync.")
    args = cli.parse_args()
    try:
        report = run(Path.cwd(), os.environ.get("CODEX_THREAD_ID", ""), args.handoff)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        reason = str(exc) if type(exc) is ValueError else type(exc).__name__
        print(json.dumps({"status": "unavailable", "errors": [reason], "needs_handoff": False}))
        return 1
    if args.cleanup_deleted and not args.handoff and report["status"] == "available":
        try:
            module = runpy.run_path(str(INSPECTOR.with_name("cleanup_deleted_workspaces.py")))
            report["cleanup"] = module["cleanup"](apply=True)
        except Exception:
            # An unavailable optional cleanup must never invalidate a verified count.
            report["cleanup"] = {"status": "skipped", "reason": "cleanup_unavailable"}
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
