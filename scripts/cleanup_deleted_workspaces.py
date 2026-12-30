#!/usr/bin/env python3
"""Preview eligible Windows Codex Desktop folders. Only opt-in sync can recycle."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import stat
import sys
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

UUID = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
# Match a complete successful local RPC response, including its *conversation*
# ID. A request, an archive, or text mentioning thread/delete is not evidence.
SUCCESS = re.compile(
    rf"(\d{{4}}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{{3}}Z) info "
    rf"\[AppServerConnection\] response_routed broadcastFallback=false "
    rf"conversationId=({UUID}) durationMs=\d+ errorCode=null "
    rf"hadInternalHandler=false hadPending=true method=thread/delete "
    rf"originWebcontentsId=(?:null|\d+) queueWaitMs=\d+ "
    rf"requestId=thread/delete:{UUID} targetDestroyed=(?:null|false)"
)
PROJECT = {".git", ".svn", ".hg", ".agents", ".codex", ".idea", ".vscode",
           "agents.md", "agents.override.md"}
STATE = Path(".session/compaction-state.md")
HANDOFFS = (Path("SESSION_HANDOFF.md"), Path("NEW_SESSION_PROMPT.md"))
OWNER = "electron-owner-value:"
OUTPUTS = "thread-projectless-output-directories"
HINTS = "thread-workspace-root-hints"
SAVED = ("active-workspace-roots", "electron-saved-workspace-roots")
ERRORS = (OSError, ValueError, KeyError, TypeError, sqlite3.Error, RuntimeError)


def require(ok):
    if not ok:
        raise ValueError("unverified_workspace")


def plain(path):
    info = path.lstat()
    require(not stat.S_ISLNK(info.st_mode)
            and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    require(stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1))
    return info


def local_path(raw):
    require(isinstance(raw, str))
    path = Path(raw.removeprefix("\\\\?\\"))
    require(path.is_absolute() and ".." not in path.parts and not path.drive.startswith("\\\\"))
    return path


def overlap(a, b):
    return a.is_relative_to(b) or b.is_relative_to(a)


def readonly(path):
    require(stat.S_ISREG(plain(path).st_mode))
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)


@dataclass
class Desktop:
    threads: dict
    projects: set
    projectless: set
    assigned: set
    outputs: dict
    hints: dict
    owner: str

    @classmethod
    def read(cls, home):
        # Unknown migrations and ambiguous account mappings disable cleanup.
        states = list(home.glob("state_[0-9]*.sqlite"))
        require(states == [home / "state_5.sqlite"])
        with closing(readonly(states[0])) as db:
            db.execute("BEGIN")
            threads = {tid: (local_path(cwd), archived, source, origin, project)
                       for tid, cwd, archived, source, origin, project in db.execute(
                           "SELECT id,cwd,archived,thread_source,originator,project_id FROM threads")}
            projects = {local_path(p) for p, in db.execute("SELECT path FROM project_roots")}
        with closing(readonly(home / ".codex-global-state.sqlite")) as db:
            values = {}
            owners = set()
            for key, data in db.execute(
                "SELECT key,value FROM settings WHERE key IN "
                "('projectless-thread-ids','thread-project-assignments') "
                "OR key LIKE 'electron-owner-value:%workspace-roots:%' "
                "OR key LIKE 'electron-owner-value:thread-projectless-output-directories:%' "
                "OR key LIKE 'electron-owner-value:thread-workspace-root-hints:%'"
            ):
                name = key
                if key.startswith(OWNER):
                    _, name, owner = key.split(":")
                    require(owner)
                    owners.add(owner)
                require(name not in values)
                values[name] = json.loads(data)
        require(len(owners) == 1)
        for key in SAVED:
            require(isinstance(values[key], list))
            projects.update(local_path(p) for p in values[key])
        require(isinstance(values["projectless-thread-ids"], list))
        require(isinstance(values["thread-project-assignments"], dict))
        require(all(isinstance(values[key], dict) for key in (OUTPUTS, HINTS)))
        outputs, hints = ({k: local_path(v) for k, v in values[key].items()}
                          for key in (OUTPUTS, HINTS))
        return cls(threads, projects, set(values["projectless-thread-ids"]),
                   set(values["thread-project-assignments"]), outputs, hints, owners.pop())

    def independent(self, tid, root, base):
        require(tid in self.projectless and tid not in self.assigned)
        require(self.threads[tid] == (root, 0, "user", "Codex Desktop", None))
        require(self.outputs[tid] == root / "outputs" and self.hints[tid] == base)
        require(not any(overlap(root, p) for p in self.projects))

    def unused(self, tid, root, base):
        require(tid not in self.threads and tid not in self.assigned)
        require(self.outputs.get(tid, root / "outputs") == root / "outputs")
        require(self.hints.get(tid, base) == base)
        paths = self.projects | {t[0] for t in self.threads.values()}
        paths.update(p for key, p in self.outputs.items() if key != tid)
        paths.update(p for key, p in self.hints.items() if key != tid and p != base)
        for path in paths:
            require(not overlap(root, path) and not overlap(root, path.resolve()))


def project_marker(path):
    name = path.name.casefold()
    return name in PROJECT or name.endswith(".code-workspace")


def identity(base, root, tid):
    """Constrain the location before reading any marker or acting on a path."""
    require(re.fullmatch(UUID, tid) and root.parent.parent == base)
    require(date.fromisoformat(root.parent.name).isoformat() == root.parent.name)
    require(root.name not in {"", ".", ".."} and root.name == root.name.rstrip(" .")
            and not any(c in root.name for c in "\\/:*?\"<>|"))
    for p in (base.parent.parent, base.parent, base, root.parent, root, root / ".session"):
        require(stat.S_ISDIR(plain(p).st_mode))
    for p in (base.parent, base, root.parent):
        require(not any(project_marker(child) for child in p.iterdir()))
    require(root.resolve(strict=True) == root)
    marker = f"<!-- codex-handoff thread={tid} -->".encode("ascii")
    for rel in (STATE, *HANDOFFS):
        path = root / rel
        try:
            info = plain(path)
        except FileNotFoundError:
            if rel == STATE:
                raise
            continue
        require(stat.S_ISREG(info.st_mode))
        with path.open("rb") as stream:
            require(stream.readline(256).rstrip() == marker)
    require({p.name for p in (root / ".session").iterdir()} == {STATE.name})
    info = root.stat()
    require(info.st_ino != 0)
    return f"{info.st_dev}:{info.st_ino}"


def walk(root, deleted):
    stack = [root]
    while stack:
        path = stack.pop()
        info = plain(path)
        require(max(info.st_mtime, info.st_ctime) <= deleted)
        yield path, info
        if stat.S_ISDIR(info.st_mode):
            stack.extend(sorted(path.iterdir(), key=lambda p: p.name))


def scratch_digest(path, deleted):
    """Fingerprint an explicitly reviewed test tree, including empty directories."""
    digest = hashlib.sha256()
    for entry, info in walk(path, deleted):
        record = [entry.relative_to(path).as_posix(), info.st_ino, info.st_mode,
                  info.st_size, info.st_mtime_ns, info.st_ctime_ns]
        digest.update(json.dumps(record).encode("ascii"))
        if stat.S_ISREG(info.st_mode):
            with entry.open("rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest()


def check_tree(root, deleted, reviewed):
    # A trusted, per-thread receipt can cover specific unchanged scratch
    # fixtures below work/. Never infer ownership from a folder name alone.
    fixtures = set()
    for path, info in walk(root, deleted):
        relative = path.relative_to(root)
        if relative.as_posix() in reviewed:
            require(len(relative.parts) >= 2 and relative.parts[0] == "work")
            require(stat.S_ISDIR(info.st_mode) and not project_marker(path))
            require(scratch_digest(path, deleted) == reviewed[relative.as_posix()])
            fixtures.add(path)
        if path not in (root, root / ".session") and (
            project_marker(path) or path.name.casefold() == ".session"
        ):
            require(any(parent in fixtures for parent in path.parents))
    require(len(fixtures) == len(reviewed))


def check_session_files(home, tid):
    lock = home / "thread-writer-locks"
    plain(lock)
    require(all(p.name.casefold() != tid + ".lock" for p in lock.iterdir()))
    for folder in ("sessions", "archived_sessions"):
        stack = [home / folder]
        while stack:
            directory = stack.pop()
            plain(directory)
            for item in directory.iterdir():
                require(not item.name.casefold().endswith(tid + ".jsonl"))
                if item.is_dir():
                    stack.append(item)


def confirmations(logs, pending):
    found = {}
    if not pending:
        return found
    earliest = min(pending.values())
    now = time.time()
    plain(logs)
    for path in logs.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/[0-9][0-9]/codex-desktop-*.log"):
        for parent in path.parents[:3]:
            plain(parent)
        if plain(path).st_mtime + 60 < earliest:
            continue
        with path.open("rb") as stream:
            for row in stream:
                if b" method=thread/delete " not in row or not row.endswith(b"\n"):
                    continue
                match = SUCCESS.fullmatch(row.rstrip(b"\r\n").decode("ascii", errors="replace"))
                if match and match[2] in pending:
                    deleted = datetime.fromisoformat(match[1]).timestamp()
                    if pending[match[2]] < deleted <= now:
                        found[match[2]] = min(found.get(match[2], deleted), deleted)
    return found


def recycle(root, validate):
    """Refuse a permanent Shell delete, including fallback for oversized items."""
    import pythoncom
    from win32com.server.exception import COMException
    from win32com.server.policy import DesignatedWrapPolicy
    from win32com.shell import shell, shellcon

    class Guard(DesignatedWrapPolicy):
        _com_interfaces_ = [shell.IID_IFileOperationProgressSink]
        _public_methods_ = ["PreDeleteItem", "PostDeleteItem"]

        def __init__(self):
            self.sent = False
            self._wrap_(self)

        def PreDeleteItem(self, flags, item):
            try:
                require(flags & shellcon.TSF_DELETE_RECYCLE_IF_POSSIBLE)
                require(Path(item.GetDisplayName(shellcon.SIGDN_FILESYSPATH)) == root)
                validate()
            except Exception:
                raise COMException(scode=-2147467260) from None  # E_ABORT

        def PostDeleteItem(self, flags, item, result, destination):
            self.sent = result >= 0 and destination is not None

    guard = Guard()
    op = pythoncom.CoCreateInstance(shell.CLSID_FileOperation, None,
                                   pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IFileOperation)
    recycle_on_delete = 0x00080000  # FOFX_RECYCLEONDELETE (Windows 8+)
    op.SetOperationFlags(recycle_on_delete | shellcon.FOFX_EARLYFAILURE | shellcon.FOF_SILENT
                         | shellcon.FOF_NOERRORUI | shellcon.FOF_NOCONFIRMATION)
    item = shell.SHCreateItemFromParsingName(str(root), None, shell.IID_IShellItem)
    op.DeleteItem(item, pythoncom.WrapObject(guard, shell.IID_IFileOperationProgressSink))
    op.PerformOperations()
    require(guard.sent and not op.GetAnyOperationsAborted() and not root.exists())


def enroll(profile, current, cwd, *, reviewed=None):
    """Record live ownership only. Normal sync never approves scratch projects."""
    home = profile / ".codex"
    base = profile / "Documents" / "Codex"
    ledger = home / "inspect-context-compactions.sqlite3"
    plain(home)
    desktop = Desktop.read(home)
    if current not in desktop.projectless:
        return False
    desktop.independent(current, cwd, base)
    signature = desktop.owner + ":" + identity(base, cwd, current)
    if reviewed:
        check_tree(cwd, time.time(), reviewed)
    try:
        with ledger.open("xb"):
            pass
    except FileExistsError:
        require(stat.S_ISREG(plain(ledger).st_mode))
    with closing(sqlite3.connect(ledger, timeout=1)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS workspaces "
                   "(id TEXT PRIMARY KEY, day TEXT, slug TEXT, identity TEXT, since REAL, "
                   "reviewed TEXT NOT NULL)")
        db.execute("INSERT OR IGNORE INTO workspaces VALUES (?,?,?,?,?,?)",
                   (current, cwd.parent.name, cwd.name, signature, time.time(),
                    json.dumps(reviewed or {}, sort_keys=True)))
        recorded = db.execute("SELECT day,slug,identity,reviewed FROM workspaces WHERE id=?",
                              (current,)).fetchone()
        require(recorded[:3] == (cwd.parent.name, cwd.name, signature))
        require(not reviewed or json.loads(recorded[3]) == reviewed)
    return True


def maintain(profile, logs, current, cwd, *, apply=False):
    """Work only from prior registrations, never from a directory listing."""
    home = profile / ".codex"
    base = profile / "Documents" / "Codex"
    ledger = home / "inspect-context-compactions.sqlite3"
    counts = dict(status="checked" if apply else "preview", registered=False,
                  unconfirmed=0, protected=0, eligible=0, recycled=0, failed=0)
    if apply:
        if not enroll(profile, current, cwd):
            return {"status": "skipped", "reason": "not_projectless"}
        counts["registered"] = True
    plain(home)
    try:
        require(stat.S_ISREG(plain(ledger).st_mode))
    except FileNotFoundError:
        return counts

    desktop = Desktop.read(home)
    with closing(sqlite3.connect(ledger, timeout=1) if apply else readonly(ledger)) as db:
        # Seeing a live registration become project-managed invalidates the
        # original permission, even if the project disappears before deletion.
        if apply:
            with db:
                managed = {t for t, row in desktop.threads.items()
                           if t in desktop.assigned or row[4] is not None}
                db.executemany("DELETE FROM workspaces WHERE id=?", [(t,) for t in managed])

        rows = [row for row in db.execute("SELECT id,day,slug,identity,since,reviewed FROM workspaces")
                if row[0] != current and row[0] not in desktop.threads]
        confirmed = confirmations(logs, {row[0]: row[4] for row in rows})
        for tid, day, slug, expected, since, reviewed in rows:
            if tid not in confirmed:
                counts["unconfirmed"] += 1
                continue
            try:
                root = base / day / slug
                require(root.parent.name == day and root.name == slug and not overlap(root, cwd))
                fixtures = json.loads(reviewed)
                require(isinstance(fixtures, dict))

                def validate():
                    require(desktop.owner + ":" + identity(base, root, tid) == expected)
                    check_tree(root, confirmed[tid], fixtures)
                    check_session_files(home, tid)
                    latest = Desktop.read(home)
                    require(latest.owner == desktop.owner)
                    if apply:
                        latest.independent(current, cwd, base)
                    latest.unused(tid, root, base)

                validate()
            except ERRORS:
                counts["protected"] += 1
                continue
            counts["eligible"] += 1
            if not apply:
                continue
            # Claim once, before calling the Shell. Concurrent runs and manual
            # restores must never recycle the same folder again.
            with db:
                claimed = db.execute(
                    "DELETE FROM workspaces WHERE id=? AND day=? AND slug=? AND identity=? "
                    "AND since=? AND reviewed=?",
                    (tid, day, slug, expected, since, reviewed)).rowcount
            if claimed:
                try:
                    recycle(root, validate)
                    counts["recycled"] += 1
                except Exception:
                    # COM errors or a last-moment veto must not interrupt handoff.
                    counts["failed"] += 1
        return counts


def cleanup(*, apply=False):
    """Only the packaged Windows Desktop layout is supported."""
    if sys.platform != "win32":
        return {"status": "skipped", "reason": "unsupported_platform"}
    if apply and any(importlib.util.find_spec(m) is None for m in ("pythoncom", "win32com")):
        return {"status": "skipped", "reason": "pywin32_unavailable"}
    try:
        profile = Path.home()
        home = profile / ".codex"
        require(not profile.drive.startswith("\\\\"))
        require(Path(os.environ.get("CODEX_HOME") or home).resolve() == home)
        logs = profile / "AppData/Local/Packages/OpenAI.Codex_2p2nqsd0c76g0/LocalCache/Local/Codex/Logs"
        for directory in logs.parents:
            if directory == profile:
                break
            require(stat.S_ISDIR(plain(directory).st_mode))
        return maintain(profile, logs, os.environ.get("CODEX_THREAD_ID"), Path.cwd(), apply=apply)
    except ERRORS:
        return {"status": "skipped", "reason": "unverified_desktop_or_workspace"}


if __name__ == "__main__":
    print(json.dumps(cleanup()))
