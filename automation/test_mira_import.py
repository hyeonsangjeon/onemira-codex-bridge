"""All subprocesses mocked. Only a synthetic private metadata database is used."""

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mira_import as M

SID = "s_20270101_000000_example0"
NEW = "s_20270101_000000_example1"
R = dict(rid="a" * 32, sid=SID, created="2027-01-01T00:00:00+09:00", duration=12000)
PARTS = [
    dict(start_ms=0, end_ms=4000, text=" English.\n한국어 "),
    dict(start_ms=4000, end_ms=6000, text=" "),
    dict(start_ms=6000, end_ms=12000, text="SYNTHETIC_PRIVATE"),
]
TITLE = "Azure GPT Transcribe · 2027-01-01"
DIGEST = "a" * 64


class TestImport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.job = base / "job"
        db = base / "metadata.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE sessions (session_id, state, source, segment_count)")
        con.executemany(
            "INSERT INTO sessions VALUES (?, ?, ?, ?)",
            [(SID, "finalized", "ble_system", 18), (NEW, "finalized", "imported", 2)],
        )
        con.commit()
        con.close()
        self.calls = []
        self.preview = dict(outcome="ready", issues=[], digest=DIGEST, segment_count=2)
        self.apply = dict(outcome="imported", session_id=NEW, digest=DIGEST)
        for mock in (patch.object(M, "DB", db), patch.object(M.subprocess, "run", self.fake)):
            mock.start()
            self.addCleanup(mock.stop)

    def fake(self, args, **kwargs):
        self.assertEqual(args[1:4], ["session", "import", "transcript"])
        path = Path(args[args.index("--from") + 1])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("SYNTHETIC_PRIVATE", " ".join(str(i) for i in args))
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        rows = json.loads(path.read_text())["segments"]
        self.assertEqual([(p["start_ms"], p["end_ms"]) for p in rows], [(0, 4000), (6000, 12000)])
        self.assertEqual(rows[0]["text"], "English. 한국어")
        self.calls.append(args)
        if args[4] == "inspect":
            response = dict(segments=rows, **self.preview)
        else:
            self.assertEqual(args[4], "apply")
            self.assertEqual(self.calls[-2][5:-1], args[5:-3])
            self.assertEqual(args[-3:], ["--expected-digest", DIGEST, "--json"])
            if self.apply == "timeout":
                raise subprocess.TimeoutExpired("synthetic", 1)
            response = self.apply
        return subprocess.CompletedProcess(args, 0, json.dumps(response).encode())

    def register(self, parts=PARTS):
        return M.register(self.job, R, parts, TITLE)

    def test_receipt_is_idempotent_private_and_exact(self):
        self.assertEqual(self.register(), NEW)
        self.assertEqual(self.register(), NEW)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(list(self.job.iterdir())), 2)
        for item in self.job.iterdir():
            self.assertNotIn("SYNTHETIC_PRIVATE", item.read_text())
        with self.assertRaisesRegex(M.S.Review, "input_changed"):
            self.register(PARTS[:-1] + [dict(PARTS[-1], text="new")])
        self.assertEqual(len(self.calls), 2)

    def test_uncertain_commit_recovered_by_preview(self):
        self.apply = "timeout"
        with self.assertRaises(M.S.Delay):
            self.register()
        self.assertFalse(list(self.job.glob(".mira-import-*")))
        self.preview.update(outcome="unchanged", session_id=NEW)
        self.assertEqual(self.register(), NEW)
        self.assertEqual([c[4] for c in self.calls], ["inspect", "apply", "inspect"])
        self.assertEqual(self.calls[0][7:], self.calls[2][7:])

    def test_idempotent_apply_replay(self):
        self.apply.update(outcome="unchanged")
        self.assertEqual(self.register(), NEW)

    def test_reject_changed_receipt_digest(self):
        self.apply.update(digest="b" * 64)
        with self.assertRaisesRegex(M.S.Review, "apply_invalid"):
            self.register()
        self.assertFalse((self.job / "mira-receipt.json").exists())

    def test_refuse_conflict_and_invalid_document(self):
        for outcome in ("invalid_document", "conflict", "digest_mismatch"):
            self.preview.update(outcome=outcome)
            with self.assertRaises(M.S.Review):
                self.register()
        self.assertTrue(all(c[4] == "inspect" for c in self.calls))

    def test_refuse_wrong_or_truncated_session(self):
        self.preview["segment_count"] = 1
        with self.assertRaisesRegex(M.S.Review, "preview_changed"):
            self.register()
        self.assertEqual(len(self.calls), 1)
        self.preview["segment_count"] = 2
        self.apply["session_id"] = SID
        with self.assertRaisesRegex(M.S.Review, "invalid_session_id"):
            self.register()
        self.assertFalse((self.job / "mira-receipt.json").exists())

    def test_missing_segments_and_invalid_times(self):
        for parts in ([], [PARTS[1]], [dict(PARTS[0], start_ms=-1)]):
            with self.assertRaises(M.S.Review):
                self.register(parts)
        self.assertFalse(self.calls)


if __name__ == "__main__":
    unittest.main()
