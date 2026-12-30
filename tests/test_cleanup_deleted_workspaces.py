"""Synthetic Desktop profiles only. Never invoke the real Windows Recycle Bin."""

import importlib.util
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
OLD = "11111111-abcd-7123-abcd-111111111111"
LIVE = "22222222-abcd-7123-abcd-222222222222"
OTHER = "33333333-abcd-7123-abcd-333333333333"


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@unittest.skipUnless(sys.version_info >= (3, 11), "Sync requires Python 3.11+")
class CleanupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        global cleaner
        cleaner = load("cleanup_deleted_workspaces")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.profile = Path(temp.name).resolve()
        self.home = self.profile / ".codex"
        for folder in ("sessions", "archived_sessions", "thread-writer-locks"):
            (self.home / folder).mkdir(parents=True)
        self.logs = self.profile / "Logs"
        self.log = self.logs / "2026/05/01/codex-desktop-test.log"
        self.log.parent.mkdir(parents=True)
        self.base = self.profile / "Documents/Codex"
        self.old = self.base / "2026-05-01/old 临时聊天"
        self.live = self.base / "2026-05-02/new-chat"
        self.state = self.home / "state_5.sqlite"
        self.settings = self.home / ".codex-global-state.sqlite"
        self.ledger = self.home / "inspect-context-compactions.sqlite3"
        self.bin = self.profile / "mock-bin"
        self.recycles = 0

        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("CREATE TABLE threads (id, cwd, archived, thread_source, originator, project_id)")
            db.execute("CREATE TABLE project_roots (path)")
            for tid, path in [(OLD, self.old), (LIVE, self.live)]:
                db.execute("INSERT INTO threads VALUES (?,?,0,'user','Codex Desktop',NULL)",
                           (tid, str(path)))
                (path / ".session").mkdir(parents=True)
                (path / "outputs").mkdir()
                (path / "work").mkdir()
                (path / "outputs/result.txt").write_text("only a test")
                for name in (cleaner.STATE, *cleaner.HANDOFFS):
                    (path / name).write_text(f"<!-- codex-handoff thread={tid} -->\n")
        with closing(sqlite3.connect(self.settings)) as db:
            db.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value)")
        self.values = {
            "projectless-thread-ids": [OLD, LIVE],
            "thread-project-assignments": {},
            "thread-projectless-output-directories": {
                OLD: str(self.old / "outputs"), LIVE: str(self.live / "outputs")},
            "thread-workspace-root-hints": {OLD: str(self.base), LIVE: str(self.base)},
            "active-workspace-roots": [], "electron-saved-workspace-roots": [],
        }
        self.write_settings()
        fake = patch.object(cleaner, "recycle", self.mock_bin)
        fake.start()
        self.addCleanup(fake.stop)
        self.now = time.time()
        clock = patch.object(cleaner.time, "time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def write_settings(self):
        with closing(sqlite3.connect(self.settings)) as db, db:
            for key, value in self.values.items():
                if key not in ("projectless-thread-ids", "thread-project-assignments"):
                    key = f"electron-owner-value:{key}:account"
                db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)",
                           (key, json.dumps(value)))

    def sql(self, statement, args=()):
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute(statement, args)

    def mock_bin(self, root, validate):
        self.assertEqual(root, self.old)
        validate()
        self.recycles += 1
        root.rename(self.bin)

    def sync(self, *, old=False, apply=True):
        return cleaner.maintain(self.profile, self.logs, OLD if old else LIVE,
                                self.old if old else self.live, apply=apply)

    def event(self, thread=OLD, when=None):
        stamp = datetime.fromtimestamp(when or self.now - 1, timezone.utc)
        return (stamp.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] +
                "Z info [AppServerConnection] response_routed broadcastFallback=false "
                f"conversationId={thread} durationMs=17 errorCode=null hadInternalHandler=false "
                "hadPending=true method=thread/delete originWebcontentsId=null queueWaitMs=0 "
                f"requestId=thread/delete:{OTHER} targetDestroyed=null\n")

    def deleted(self):
        self.assertTrue(self.sync(old=True)["registered"])
        self.now += 10
        self.sql("DELETE FROM threads WHERE id=?", (OLD,))
        self.log.write_text(self.event())
        os.utime(self.log, (self.now, self.now))

    def assert_protected(self):
        self.assertEqual(self.sync()["protected"], 1)
        self.assertEqual(self.recycles, 0)
        self.assertTrue(self.old.is_dir())

    def test_success_without_stale_mappings_preview_and_restore(self):
        self.assertEqual(self.sync(apply=False)["eligible"], 0)
        self.assertFalse(self.ledger.exists())
        self.deleted()
        self.values["projectless-thread-ids"].remove(OLD)
        for key in ("thread-projectless-output-directories", "thread-workspace-root-hints"):
            del self.values[key][OLD]
        self.write_settings()
        self.assertEqual(self.sync(apply=False)["eligible"], 1)
        self.assertTrue(self.old.is_dir())
        self.assertEqual(self.sync()["recycled"], 1)
        self.assertFalse(self.old.exists())
        self.assertEqual((self.bin / "outputs/result.txt").read_text(), "only a test")
        self.assertTrue((self.live / cleaner.STATE).exists())
        self.bin.rename(self.old)
        self.assertEqual(self.sync()["recycled"], 0)
        self.assertEqual(self.recycles, 1)

    def test_no_enrollment_no_cleanup_even_with_state_file_and_success(self):
        self.sql("DELETE FROM threads WHERE id=?", (OLD,))
        self.now += 10
        self.log.write_text(self.event())
        self.assertEqual(self.sync()["eligible"], 0)
        self.assertTrue(self.old.exists())

    def test_independence_requires_live_desktop_user_and_exact_output(self):
        self.sql("UPDATE threads SET project_id='p' WHERE id=?", (OLD,))
        with self.assertRaises(ValueError):
            self.sync(old=True)
        self.sql("UPDATE threads SET project_id=NULL,thread_source='subagent'")
        with self.assertRaises(ValueError):
            self.sync(old=True)
        self.sql("UPDATE threads SET thread_source='user'")
        self.values["thread-projectless-output-directories"][OLD] = str(self.live / "outputs")
        self.write_settings()
        with self.assertRaises(ValueError):
            self.sync(old=True)
        self.assertFalse(self.ledger.exists())

    def test_archive_and_missing_or_unconfirmed_threads(self):
        self.assertTrue(self.sync(old=True)["registered"])
        self.now += 10
        self.log.write_text(self.event())
        self.assertEqual(self.sync()["eligible"], 0)
        self.sql("UPDATE threads SET archived=1 WHERE id=?", (OLD,))
        self.assertEqual(self.sync()["eligible"], 0)
        self.sql("DELETE FROM threads WHERE id=?", (OLD,))
        good = self.event()
        for event in ["", self.event(OTHER), self.event(when=self.now - 20),
                      self.event(when=self.now + 20), "prefix " + good, good.rstrip(),
                      good.replace("errorCode=null", "errorCode=-1"),
                      good.replace("thread/delete", "thread/archive"),
                      good.replace("hadPending=true", "hadPending=false")]:
            with self.subTest(event=event):
                self.log.write_text(event)
                self.assertEqual(self.sync()["unconfirmed"], 1)
                self.assertTrue(self.old.is_dir())
        self.assertEqual(self.recycles, 0)

    def test_surviving_threads_projects_rollouts_and_locks(self):
        self.deleted()
        for path in [self.old, self.old.parent, self.old / "outputs"]:
            self.sql("INSERT INTO threads VALUES (?,?,1,'user','Codex Desktop',NULL)",
                     (OTHER, str(path)))
            self.assert_protected()
            self.sql("DELETE FROM threads WHERE id=?", (OTHER,))
            self.sql("INSERT INTO project_roots VALUES (?)", (str(path),))
            self.assert_protected()
            self.sql("DELETE FROM project_roots")
        for rel in [f"thread-writer-locks/{OLD.upper()}.LOCK",
                    f"archived_sessions/rollout-x-{OLD.upper()}.JSONL",
                    f"sessions/2026/05/01/rollout-x-{OLD}.jsonl"]:
            path = self.home / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
            self.assert_protected()
            self.assertTrue(path.exists())
            path.unlink()
        self.assertEqual(self.sync()["recycled"], 1)

    def test_saved_roots_other_output_mappings_and_project_assignment(self):
        self.deleted()
        for key, value in [
            ("electron-saved-workspace-roots", [str(self.old)]),
            ("active-workspace-roots", [str(self.old / "work")]),
            ("thread-project-assignments", {OLD: {"projectId": "p"}}),
            ("thread-workspace-root-hints", {LIVE: str(self.base), OTHER: str(self.old)}),
            ("thread-projectless-output-directories",
             {OTHER: str(self.old / "outputs"), LIVE: str(self.live / "outputs")}),
        ]:
            before = self.values[key]
            self.values[key] = value
            self.write_settings()
            self.assert_protected()
            self.values[key] = before

    def test_changed_owner_projects_extra_state_and_hardlinks(self):
        self.deleted()
        for rel in [".git", "work/nested/.git", "outputs/AGENTS.md", ".session/threads",
                    "work/project.code-workspace"]:
            path = self.old / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
            self.assert_protected()
            path.unlink()
        share = self.old / "outputs/shared"
        os.link(self.live / "outputs/result.txt", share)
        self.assert_protected()
        share.unlink()
        (self.old / cleaner.HANDOFFS[0]).write_text("other user's notes")
        self.assert_protected()

    def test_changed_after_delete_and_reused_directory(self):
        self.deleted()
        output = self.old / "outputs/result.txt"
        os.utime(output, (self.now, self.now))
        self.assert_protected()
        os.utime(output, (self.now - 3, self.now - 3))
        self.old.rename(self.bin)
        (self.old / ".session").mkdir(parents=True)
        (self.old / cleaner.STATE).write_bytes((self.bin / cleaner.STATE).read_bytes())
        self.assert_protected()

    def test_link_or_windows_junction_to_external_project(self):
        self.deleted()
        alias = self.old / "work/alias"
        if sys.platform == "win32":
            import _winapi
            _winapi.CreateJunction(str(self.live), str(alias))
        else:
            alias.symlink_to(self.live, target_is_directory=True)
        self.assert_protected()
        self.assertTrue((self.live / "outputs/result.txt").exists())

    def test_only_reviewed_unchanged_scratch_below_work(self):
        fixture = self.old / "work/demo"
        (fixture / ".git").mkdir(parents=True)
        sample = fixture / "AGENTS.md"
        sample.write_text("synthetic project")
        self.now += 1
        reviewed = {"work/demo": cleaner.scratch_digest(fixture, self.now)}
        self.assertTrue(cleaner.enroll(self.profile, OLD, self.old, reviewed=reviewed))
        self.deleted()
        self.assertEqual(self.sync(apply=False)["eligible"], 1)
        self.sql("INSERT INTO project_roots VALUES (?)", (str(fixture),))
        self.assert_protected()
        self.sql("DELETE FROM project_roots")
        (self.old / "work/other").mkdir()
        (self.old / "work/other/.git").mkdir()
        self.assert_protected()
        (self.old / "work/other/.git").rmdir()
        sample.write_text("changed since review")
        self.assert_protected()

    def test_observed_project_transfer_revokes_registration(self):
        self.sync(old=True)
        self.sql("UPDATE threads SET project_id='new-project' WHERE id=?", (OLD,))
        self.assertEqual(self.sync()["eligible"], 0)
        self.now += 10
        self.sql("DELETE FROM threads WHERE id=?", (OLD,))
        self.log.write_text(self.event())
        self.assertEqual(self.sync()["eligible"], 0)
        self.assertEqual(self.recycles, 0)

    def test_malformed_output_mapping_is_rejected(self):
        self.deleted()
        self.values["thread-projectless-output-directories"] = []
        self.write_settings()
        with self.assertRaises(ValueError):
            self.sync(apply=False)
        self.assertTrue(self.old.is_dir())

    def test_parent_project_and_mixed_or_changed_accounts(self):
        self.deleted()
        (self.old.parent / ".git").mkdir()
        self.assert_protected()
        (self.old.parent / ".git").rmdir()
        with closing(sqlite3.connect(self.settings)) as db, db:
            db.execute("UPDATE settings SET key=replace(key,':account',':another') "
                       "WHERE key LIKE '%thread-workspace-root-hints%'")
        with self.assertRaises(ValueError):
            self.sync()
        with closing(sqlite3.connect(self.settings)) as db, db:
            db.execute("UPDATE settings SET key=replace(key,':account',':another')")
        self.assertEqual(self.sync(apply=False)["protected"], 1)
        with self.assertRaises(ValueError):
            self.sync()
        self.assertEqual(self.recycles, 0)

    def test_sync_opt_in_is_isolated_from_count_and_handoff(self):
        sync = load("sync_compaction_state")
        for flags, status, expected in [
            ([], "available", False),
            (["--cleanup-deleted"], "available", True),
            (["--cleanup-deleted", "--handoff"], "already_saved", False),
            (["--cleanup-deleted"], "skipped", False),
            (["--cleanup-deleted"], "unavailable", False),
        ]:
            with (
                self.subTest(flags=flags, status=status),
                patch.object(sys, "argv", ["sync_compaction_state.py", *flags]),
                patch.object(sync, "run", return_value={"status": status, "needs_handoff": True}),
                patch.object(sync.runpy, "run_path", side_effect=ImportError) as loader,
                redirect_stdout(io.StringIO()) as out,
            ):
                self.assertEqual(sync.main(), 0)
                report = json.loads(out.getvalue())
                self.assertEqual(report["status"], status)
                self.assertTrue(report["needs_handoff"])
                self.assertEqual(loader.called, expected)
                self.assertEqual("cleanup" in report, expected)

    def test_boundary_and_traversal(self):
        for path in [self.base, self.base.parent, self.home, self.old.parent,
                     self.old / "outputs", self.base / "2026-02-30/fake",
                     self.base / "2026-05-01/..", self.base / "other/../2026-05-01/alias"]:
            with self.subTest(path=path), self.assertRaises((ValueError, OSError)):
                cleaner.identity(self.base, path, OLD)

    def test_last_moment_change_and_recycle_failure_are_safe(self):
        self.deleted()
        completed = []

        def shell(root, validate):
            self.sql("INSERT INTO project_roots VALUES (?)", (str(root),))
            validate()
            completed.append(root)

        with patch.object(cleaner, "recycle", shell):
            self.assertEqual(self.sync()["failed"], 1)
        self.assertEqual(completed, [])
        self.assertTrue(self.old.is_dir())
        self.assertEqual(self.sync()["eligible"], 0)

    def test_schema_drift_disables_cleanup(self):
        self.deleted()
        (self.home / "state_6.sqlite").touch()
        with self.assertRaises(ValueError):
            self.sync()
        self.assertTrue(self.old.is_dir())


if __name__ == "__main__":
    unittest.main()
