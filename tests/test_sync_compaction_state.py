"""CLI tests with isolated workspaces and synthetic, never live, sessions."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "sync_compaction_state.py"
STATE = Path(".session/compaction-state.md")
HANDOFF = Path("SESSION_HANDOFF.md")
PROMPT = Path("NEW_SESSION_PROMPT.md")
PRIVATE = "synthetic message that must stay in the rollout"


def snapshot(directory: Path) -> dict:
    return {
        path.relative_to(directory): (
            (path.stat().st_mtime_ns, path.read_bytes()) if path.is_file() else None
        )
        for path in directory.rglob("*")
    }


@unittest.skipUnless(sys.version_info >= (3, 11), "The optional sync helper needs Python 3.11+")
class SyncTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / "codex"
        self.sessions = self.home / "sessions"
        self.sessions.mkdir(parents=True)
        self.root = self.home.parent / "example 项目"
        (self.root / ".git").mkdir(parents=True)

    def rollout(self, count=5, tid="alpha"):
        records = [{"type": "session_meta", "payload": {"id": tid}}]
        for number in range(1, count + 1):
            records.extend([
                {
                    "type": "compacted",
                    "timestamp": "2026-01-01T00:01:00Z",
                    "payload": {"window_number": number, "replacement_history": [PRIVATE]},
                },
                {
                    "type": "event_msg",
                    "payload": {"type": "context_compacted", "thread_id": tid},
                },
            ])
        path = self.sessions / f"rollout-test-{tid}.jsonl"
        path.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
        return path

    def cli(self, tid="alpha", *, cwd=None, body=None, error=False):
        cmd = [sys.executable, "-I", "-B", "-X", "utf8", str(SCRIPT)]
        if body is not None:
            cmd.append("--handoff")
        result = subprocess.run(
            cmd, cwd=cwd or self.root, timeout=20, capture_output=True,
            input=(body or "").encode("utf-8"),
            env=dict(os.environ, CODEX_HOME=str(self.home), CODEX_THREAD_ID=tid),
        )
        self.assertEqual(result.returncode, int(error), (result.stdout, result.stderr))
        self.assertNotIn(PRIVATE.encode(), result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_threshold_and_utf8_prompt_are_idempotent(self):
        self.rollout(4)
        self.assertFalse(self.cli()["needs_handoff"])
        self.assertEqual(self.cli(body="early", error=True)["errors"], ["threshold_not_reached"])
        self.assertFalse((self.root / HANDOFF).exists())
        self.assertFalse((self.root / PROMPT).exists())
        self.rollout()
        before = snapshot(self.sessions)
        decision = self.cli()
        self.assertEqual(decision["compaction_count"], 5)
        self.assertTrue(decision["needs_handoff"])
        self.assertEqual(self.cli(body=" ", error=True)["errors"], ["empty_handoff"])
        summary = "已验证本次变更。下一步，复核构建。"
        saved = self.cli(body=summary)
        self.assertEqual(saved["status"], "handoff_saved")
        self.assertIn(summary, (self.root / HANDOFF).read_text(encoding="utf-8"))
        self.assertIn(str(self.root / HANDOFF), (self.root / PROMPT).read_text(encoding="utf-8"))
        files = snapshot(self.root)
        self.assertEqual(self.cli(body="replacement")["status"], "already_saved")
        self.assertEqual(snapshot(self.root), files)
        self.assertFalse(self.cli()["needs_handoff"])
        self.assertEqual(snapshot(self.sessions), before)
        for path in (STATE, HANDOFF, PROMPT):
            self.assertNotIn(PRIVATE, (self.root / path).read_text(encoding="utf-8"))

    def test_bad_or_missing_rollout_never_writes(self):
        before = snapshot(self.root)
        self.assertEqual(self.cli()["status"], "unavailable")
        for invalid in ("", "..", "../alpha", "NUL"):
            self.assertFalse(self.cli(invalid, error=True)["needs_handoff"])
        self.assertEqual(snapshot(self.root), before)
        path = self.rollout(1)
        self.cli()
        before = snapshot(self.root)
        with path.open("a", encoding="utf-8") as stream:
            stream.write("{")
        self.assertEqual(self.cli()["status"], "inconsistent")
        self.assertEqual(snapshot(self.root), before)

    def test_project_takes_precedence_even_inside_a_skill_submodule(self):
        policy = self.root / "AGENTS.md"
        policy.write_text("Use $inspect-context-compactions for handoff.", encoding="utf-8")
        sub = self.root / ".agents/skills/inspect-context-compactions"
        (sub / "scripts").mkdir(parents=True)
        (sub / ".git").write_text("gitdir: example", encoding="utf-8")
        (self.root / HANDOFF).write_text("project file", encoding="utf-8")
        original = snapshot(self.root)
        for cwd in (self.root, sub / "scripts"):
            for body in (None, "draft"):
                result = self.cli(cwd=cwd, body=body)
                self.assertEqual(result["reason"], "project_managed")
                self.assertEqual(Path(result["policy_path"]), policy)
                self.assertFalse(result["written"])
        self.assertEqual(snapshot(self.root), original)

    def test_override_boundary_and_recheck_before_handoff(self):
        self.rollout()
        (self.root / "AGENTS.md").write_text("Use SESSION_HANDOFF.md", encoding="utf-8")
        override = self.root / "AGENTS.override.md"
        override.write_text("Use consistent indentation.", encoding="utf-8")
        self.assertTrue(self.cli()["needs_handoff"])
        override.write_text("## 上下文压缩检查", encoding="utf-8-sig")
        before = snapshot(self.root)
        self.assertEqual(self.cli(body="draft")["reason"], "project_managed")
        self.assertEqual(snapshot(self.root), before)
        inner = self.root / "independent"
        (inner / ".git").mkdir(parents=True)
        self.assertTrue(self.cli(cwd=inner)["needs_handoff"])

    def test_custom_project_handoffs(self):
        self.rollout()
        for rule in (
            "After five context compactions, see docs/handoff.md.",
            "压缩 3 次后写交接到 docs/continue.md。",
            "Use .codex/scripts/sync_compaction_state.py after every compaction.",
        ):
            with self.subTest(rule=rule):
                (self.root / "AGENTS.md").write_text(rule, encoding="utf-8")
                before = snapshot(self.root)
                self.assertEqual(self.cli()["reason"], "project_managed")
                self.assertEqual(snapshot(self.root), before)

    def test_local_hooks_and_unrelated_configuration(self):
        config = self.root / ".codex"
        config.mkdir()
        (config / "config.toml").write_text(
            '[[skills.config]]\nname="inspect-context-compactions"\nenabled=true',
            encoding="utf-8",
        )
        self.assertEqual(self.cli()["status"], "unavailable")
        for file, content in [
            ("hooks.json", '{"hooks":{"SessionStart":[{"command":"inspect_context_compactions.py"}]}}'),
            ("config.toml", '[[hooks.SessionStart]]\ncommand="save SESSION_HANDOFF.md"'),
        ]:
            with self.subTest(file=file):
                (config / file).write_text(content, encoding="utf-8")
                self.assertEqual(self.cli()["reason"], "project_managed")
                (config / file).unlink()
        self.assertFalse((self.root / ".session").exists())

    def test_unowned_files_and_distinct_threads(self):
        original = self.root / HANDOFF
        original.write_text("user notes", encoding="utf-8")
        for tid in ("alpha", "beta"):
            self.rollout(6, tid)
            report = self.cli(tid)
            self.assertTrue(report["needs_handoff"])
            dest = self.root / ".session/threads" / tid
            self.assertEqual(Path(report["state_path"]), dest / STATE.name)
            self.cli(tid, body=tid)
            self.assertIn(str(dest / HANDOFF), (dest / PROMPT).read_text(encoding="utf-8"))
        self.assertEqual(original.read_text(encoding="utf-8"), "user notes")
        self.assertFalse((self.root / STATE).exists())

    def test_concurrent_clients_claim_one_location_per_thread(self):
        ids = ["alpha", "beta"] * 3
        for tid in set(ids):
            self.rollout(tid=tid)
        with ThreadPoolExecutor(max_workers=len(ids)) as pool:
            runs = list(pool.map(self.cli, ids))
            saves = list(pool.map(lambda tid: self.cli(tid, body=tid), ids))
        for tid in set(ids):
            paths = {r["state_path"] for key, r in zip(ids, runs) if key == tid}
            self.assertEqual(len(paths), 1)
            self.assertTrue(all(r["needs_handoff"] for key, r in zip(ids, runs) if key == tid))
            self.assertFalse(self.cli(tid)["needs_handoff"])
        self.assertEqual(len({r["handoff_path"] for r in saves}), 2)
        self.assertTrue((self.root / HANDOFF).is_file())
        self.assertEqual(sum(f.is_file() for f in self.root.rglob("*")), 6)


if __name__ == "__main__":
    unittest.main()
