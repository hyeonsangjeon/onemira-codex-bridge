"""Offline tests use a synthetic session and a private database, no production writes."""

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import summary as s
import worker as w
from smoke import make


class Suite(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        f = Path(tmp.name).resolve()
        self.f = f
        replacement = patch.multiple(
            w,
            DATA=f / "input",
            STATE=f / "state",
            ROOT=f,
            TRANSCRIPTS=f / "text",
            OUTPUT=f / "summary",
        )
        replacement.start()
        self.addCleanup(replacement.stop)
        w.storage()
        (w.DATA / "state").mkdir(parents=True)
        self.c = sqlite3.connect(w.DATA / "state/mira.db")
        self.addCleanup(self.c.close)
        self.c.executescript("""
        CREATE TABLE sessions (session_id TEXT,created_at TEXT,source TEXT,state TEXT,duration_ms INTEGER,segment_count INTEGER,recording_id BLOB,rendered_path TEXT);
        CREATE TABLE runtime_state_artifacts(namespace TEXT,artifact_key TEXT,lifecycle_state TEXT,payload BLOB);
        """)
        self.t = time.time()
        self.origin = "2026-12-31T19:00:00+09:00"
        self.cfg = {
            "device": s.digest(b"test-only"),
            "thread": s.THREAD,
            "since": w.instant(self.origin) - 1,
            "ignore": [],
        }
        w.write(w.STATE / "config.json", self.cfg)
        self.calls = 0

        def fake(job, text, title, output):
            self.calls += 1
            assert "test" in text or "테스트" in text
            return "# Test\n" + "\n".join(s.HEADINGS)

        mock = patch.object(s, "summarize", side_effect=fake)
        mock.start()
        self.addCleanup(mock.stop)

    def source(
        self,
        i=1,
        source="ble_system",
        serial="test-only",
        state="finalized",
        kind="text",
        phase="completed",
        other=False,
        created=None,
    ):
        rid = "%032x" % i
        sid = "s_20261231_190000_%016x" % i
        ref = "context/" + sid + "/session.md"
        self.c.execute(
            "INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?)",
            (sid, created or self.origin, source, state, 25000, 1, bytes.fromhex(rid), ref),
        )
        p = json.dumps(
            dict(
                deviceSN=serial,
                origin="deviceOnly" if source == "backfill" else "liveTimeline",
                committedSessionID=sid if not other else "s_wrong",
                resultKind=kind,
            )
        ).encode()
        self.c.execute(
            "INSERT INTO runtime_state_artifacts VALUES(?,?,?,?)",
            ("recording-asr-v1", rid, phase, p),
        )
        self.c.commit()
        page = w.DATA / ref
        (page.parent / "audio").mkdir(parents=True)
        page.write_text(
            f"---\nkind: session\nsession_id: {sid}\nsource: {source}\nrecording_id: {rid}\nstate: finalized\nfinalized_at: {self.origin}\nduration_ms: 25000\ntracks:\n- path: audio/ble.wav\n---\n[00:00:00 - 00:00:24] <C1> synthetic test\n"
        )
        return page

    def eligible(self):
        return list(w.candidates(self.cfg))

    def test_scope(self):
        self.source(1, state="recording")
        self.source(2, source="imported")
        self.source(3, serial="wrong")
        self.source(4, kind="empty")
        self.source(5, phase="working")
        self.source(6, other=True)
        self.source(7, created="2026-12-31T09:00:00+00:00")
        self.source(8)
        self.cfg["ignore"].append("%032x" % 8)
        self.assertFalse(self.eligible())
        self.source(9, source="backfill")
        self.source(10)
        self.assertEqual(len(self.eligible()), 2)

    def test_stable_and_unique(self):
        p = self.source()
        (r,) = self.eligible()

        def run(n):
            return w.dispatch(r, self.cfg, self.t + n)

        self.assertEqual(run(0), "settling")
        self.assertEqual(run(3), "settling")
        p.write_text(p.read_text() + "\n")
        self.assertEqual(run(22), "settling")
        self.assertEqual(run(42), "complete")
        self.assertEqual(run(60), "complete")
        self.assertEqual(self.calls, 1)
        self.assertEqual(len(list(w.OUTPUT.glob("*.md"))), 1)
        self.assertEqual(len(list(w.TRANSCRIPTS.glob("*.txt"))), 1)
        self.assertEqual(next(w.OUTPUT.iterdir()).stat().st_mode & 0o777, 0o600)

    def test_incomplete_then_finished(self):
        p = self.source()
        (r,) = self.eligible()
        data = p.read_bytes()
        p.write_bytes(data[:45])
        w.dispatch(r, self.cfg, self.t)
        self.assertEqual(w.dispatch(r, self.cfg, self.t + 20), "retry")
        self.assertEqual(self.calls, 0)
        p.write_bytes(data)
        self.assertEqual(w.dispatch(r, self.cfg, self.t + 3600), "settling")
        self.assertEqual(w.dispatch(r, self.cfg, self.t + 3620), "complete")

    def test_preserve_summary(self):
        self.source()
        (r,) = self.eligible()
        out = w.OUTPUT / (w.basename(r) + ".md")
        out.write_text("kept")
        w.dispatch(r, self.cfg, self.t)
        self.assertEqual(w.dispatch(r, self.cfg, self.t + 20), "review")
        self.assertEqual(self.calls, 0)
        self.assertEqual(out.read_text(), "kept")

    def test_pause(self):
        self.source()
        (w.STATE / "paused").touch()
        w.run()
        self.assertEqual(self.calls, 0)
        self.assertFalse(list((w.STATE / "jobs").iterdir()))

    def test_no_replay_when_ambiguous(self):
        self.source()
        (r,) = self.eligible()
        w.dispatch(r, self.cfg, self.t)
        with patch.object(s, "summarize", side_effect=s.Review("timeout_check_turn")):
            self.assertEqual(w.dispatch(r, self.cfg, self.t + 20), "review")
        self.assertEqual(w.dispatch(r, self.cfg, self.t + 9999), "review")
        self.assertEqual(self.calls, 0)

    def test_link_blocked(self):
        p = self.source()
        (r,) = self.eligible()
        src = self.f / "unrelated"
        src.write_text("blocked")
        (p.parent / "audio" / "ble.wav").symlink_to(src)
        self.assertEqual(w.dispatch(r, self.cfg, self.t), "retry")
        self.assertEqual(self.calls, 0)

    @unittest.skipUnless(
        os.environ.get("ONEMIRA_TEST_WHISPER") == "1", "optional local speech test"
    )
    def test_real_local_stt(self):
        p = self.source(source="backfill")
        voice = p.parent / "audio/ble.wav"
        make(voice, self.f)
        (r,) = self.eligible()
        w.dispatch(r, self.cfg, self.t)
        self.assertEqual(w.dispatch(r, self.cfg, self.t + 20), "complete")
        job = w.STATE / "jobs" / w.key(r)
        state = w.load(job / "status.json")
        self.assertEqual(state["metrics"]["languages"], ["ko", "en"])
        self.assertEqual(self.calls, 1)
        self.assertFalse(list((w.STATE / "local-tmp").iterdir()))
        self.assertTrue(voice.exists())

    def test_online_meeting(self):
        p = self.source()
        p.write_text(p.read_text().replace("tracks:", "tracks:\n- path: audio/system.wav"))
        with __import__("wave").open(str(p.parent / "audio/system.wav"), "wb") as out:
            out.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            out.writeframes(bytes([100, 0]) * 16000)
        (r,) = self.eligible()
        self.assertEqual(w.transcribe(r)[1]["fallback"], "combined_tracks")

    def test_detector_quiet_system(self):
        path = self.f / "empty.wav"
        with __import__("wave").open(str(path), "wb") as out:
            out.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            out.writeframes(bytes(32000))
        self.assertFalse(w.contains_system_audio(path))

    def test_chunks(self):
        self.assertTrue(all(len(x) <= 42000 for x in s.split("hello" * 65000)))
        self.assertEqual("".join(s.split("abc" * 70000)), "abc" * 70000)


if __name__ == "__main__":
    unittest.main()
