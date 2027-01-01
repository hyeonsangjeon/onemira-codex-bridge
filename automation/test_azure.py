"""Run without network, real C1 access, app imports, or a Codex turn."""

import io
import sys
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import azure_stt as a
import mira_import as m
import summary as s
import tests
import worker as w


class Worker(unittest.TestCase):
    setUp = tests.Suite.setUp
    source = tests.Suite.source

    def ready(self):
        p = self.source()
        p.write_text(
            p.read_text().replace(
                "- path: audio/ble.wav",
                "- segments:\n  - audio_path: audio/ble.wav\n    started_at_ms: 0\n  kind: ble\n"
                "- segments:\n  - audio_path: audio/system.wav\n    started_at_ms: 1360\n  kind: system",
            )
        )
        (p.parent / "audio/ble.wav").write_bytes(a.wav(bytes([120, 0]) * 16000 * 25))
        (p.parent / "audio/system.wav").write_bytes(a.wav(bytes([220, 0]) * 16000 * 23))
        (r,) = w.candidates(self.cfg)
        self.cfg["azure"] = dict(
            mode="azure-gpt-transcribe", since=w.instant(self.origin) - 1, exclude=[]
        )
        w.write(w.STATE / "config.json", self.cfg)
        return r

    def test_gates(self):
        r = self.ready()
        cfg = self.cfg
        self.assertTrue(w.use_azure(r, cfg))
        cfg["azure"]["since"] += 2
        self.assertFalse(w.use_azure(r, cfg))
        cfg["azure"]["since"] -= 2
        self.assertTrue(w.use_azure(r, cfg))
        cfg["azure"]["exclude"] = [r["rid"]]
        self.assertFalse(w.use_azure(r, cfg))
        cfg["azure"]["exclude"] = []
        for key, value in [
            ("source", "imported"),
            ("origin", "no"),
            ("device", "other"),
            ("kind", "empty"),
        ]:
            self.assertFalse(w.use_azure(dict(r, **{key: value}), cfg))
        cfg["ignore"].append(r["rid"])
        self.assertFalse(w.use_azure(r, cfg))

    def test_two_streams(self):
        r = self.ready()
        job = w.STATE / "jobs" / (w.key(r) + "-azure")
        old = w.TRANSCRIPTS / (w.basename(r) + ".txt")
        old.write_text("old")

        def run(n):
            return w.dispatch(r, self.cfg, self.t + n)

        with (
            patch.object(a, "login", return_value="stub"),
            patch.object(a, "request", return_value=("test", 0)) as send,
            patch.object(m, "register", side_effect=[s.Delay("timeout"), "s_new_session"]) as reg,
        ):
            self.assertEqual(run(0), "settling")
            self.assertEqual(run(13), "retry")
            self.assertEqual(run(5000), "complete")
            self.assertEqual(run(6000), "complete")
            self.assertEqual(reg.call_count, 2)
            self.assertEqual(send.call_count, 1)
            with wave.open(io.BytesIO(send.call_args.args[1]), "rb") as f:
                self.assertEqual(f.getnframes(), 400000)
                self.assertEqual(f.readframes(1), bytes([60, 0]))
                f.setpos(1360 * 16)
                self.assertEqual(f.readframes(1), bytes([170, 0]))
            self.assertEqual(self.calls, 1)
            self.assertEqual(old.read_text(), "old")
            self.assertFalse(list((job / "chunks").glob("*.json")))
            self.assertEqual(w.load(job / "status.json")["mira_session_id"], "s_new_session")
            self.assertEqual(len(list(w.TRANSCRIPTS.glob("*.txt"))), 2)

    def test_block_empty(self):
        r = self.ready()
        with (
            patch.object(a, "login", return_value="stub"),
            patch.object(a, "request", return_value=("", 0)),
            patch.object(m, "register") as reg,
        ):
            w.dispatch(r, self.cfg, self.t)
            self.assertEqual(w.dispatch(r, self.cfg, self.t + 30), "review")
            reg.assert_not_called()
            self.assertFalse(self.calls)

    def test_second_check(self):
        r = self.ready()
        w.dispatch(r, self.cfg, self.t)
        with (
            patch.object(a, "login", side_effect=lambda cfg: (w.STATE / "paused").touch()),
            patch.object(a, "request") as send,
        ):
            self.assertEqual(w.dispatch(r, self.cfg, self.t + 30), "retry")
            send.assert_not_called()

    def test_wrong_identity(self):
        with patch.object(
            a.subprocess, "check_output", return_value=b'{"tenant":"X","sub":"Y","token":"test"}'
        ):
            with self.assertRaises(s.Review):
                a.login(dict(subscription="Y", tenant="Z"))

    def test_hint_choice(self):
        pref = "[00:00:11 - 00:00:20] <Speaker 1> "
        korean = "테스트할 예정입니다. " * 10
        eng = "We have an English meeting today to discuss the recent changes. " * 3
        self.assertEqual(a.languages(pref + korean, 0, 50000)[0], "ko")
        self.assertEqual(a.languages(pref + eng, 0, 50000)[0], "en")
        self.assertEqual(a.languages(pref + korean + eng, 0, 50000)[0], None)
        self.assertEqual(a.languages(pref + korean, 15000, 50000)[0], None)

    def test_contiguous(self):
        with patch.object(
            a, "mix", side_effect=lambda tracks, start, end: bytes([0]) * (end - start) * 32
        ):
            runs = [(x, y, len(d)) for x, y, d in a.slices([], 4120540)]
            self.assertEqual(runs[0][0], 0)
            self.assertEqual(runs[-1][1], 4120540)
            self.assertTrue(all(a1[1] == a2[0] for a1, a2 in zip(runs, runs[1:])))
            self.assertTrue(all(0 < y - x <= 220000 and n == 32 * (y - x) for x, y, n in runs))


if __name__ == "__main__":
    unittest.main()
