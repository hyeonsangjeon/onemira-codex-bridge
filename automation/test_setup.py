"""Exercise enrollment with isolated paths, fake IDs, and no user services."""

import plistlib
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import azure_stt
import install
import settings
import summary as s
import worker as w


class TestSetup(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.root = base
        self.workspace = base / "notes"
        self.workspace.mkdir()
        config = base / "config.json"
        config.write_text("{}")
        config.chmod(0o600)
        thread = str(uuid.uuid4())
        azure = {"subscription": str(uuid.uuid4()), "tenant": str(uuid.uuid4())}
        for context in (
            patch.multiple(
                settings,
                HOME=base,
                CONFIG=config,
                THREAD=thread,
                WORKSPACE=self.workspace,
                values={"workspace": str(self.workspace)},
                AZURE=azure,
                AZURE_HOST="example.openai.azure.com",
                AZURE_DEPLOYMENT="gpt-transcribe",
                MODE="azure",
                CLI=Path(sys.executable),
                MIRA=Path(sys.executable),
                AZ=Path(sys.executable),
            ),
            patch.multiple(
                w,
                STATE=base / "state",
                DATA=base / "input",
                ROOT=self.workspace,
                OUTPUT=self.workspace / "Summaries",
                TRANSCRIPTS=self.workspace / "Transcripts",
            ),
            patch.object(s, "THREAD", thread),
            patch.object(s, "lookup", return_value=base / "mock.jsonl"),
            patch.object(w, "rows", side_effect=lambda: self.data),
        ):
            context.start()
            self.addCleanup(context.stop)
        self.data = [self.recording(1)]

    def recording(self, number):
        sid = "s_test_%08d" % number
        return dict(
            sid=sid,
            rid="%032x" % number,
            device="synthetic-device",
            source="ble",
            state="finalized",
            phase="completed",
            kind="text",
            origin="liveTimeline",
            segments=1,
            duration=1000,
            commit_id=sid,
            created="2000-01-01T00:00:00+00:00",
            path=f"context/{sid}/session.md",
        )

    def test_enrollment(self):
        w.initialize()
        saved = w.load(w.STATE / "config.json")
        self.assertEqual(list(w.candidates(saved)), [])
        pending = self.recording(2)
        self.data.append(pending)
        self.assertEqual(list(w.candidates(saved)), [])
        pending["created"] = "2099-01-01T00:00:00+00:00"
        self.assertEqual(list(w.candidates(saved)), [pending])
        self.assertTrue(w.use_azure(pending, saved))
        w.initialize()
        self.assertEqual(saved, w.load(w.STATE / "config.json"))
        with patch.object(settings, "AZURE_HOST", "newexample.openai.azure.com"):
            with self.assertRaisesRegex(s.Review, "routing_changed"):
                w.check_installation(saved)

    def test_multiple_devices(self):
        self.data.append(dict(self.recording(2), device="another-device"))
        with self.assertRaisesRegex(s.Review, "device_not_unique"):
            w.initialize()

    def test_destinations(self):
        azure_stt.validate_endpoint("example.openai.azure.com", "stt")
        for host in [
            "example.com",
            "a.b.openai.azure.com",
            "example.openai.azure.com:443",
            "example.openai.azure.com/extra",
        ]:
            with self.assertRaises(s.Review):
                azure_stt.validate_endpoint(host, "stt")
        with self.assertRaises(s.Review):
            azure_stt.validate_endpoint("example.openai.azure.com", "a?b=c")

    def test_local_only_enrollment(self):
        with patch.object(settings, "MODE", "local"):
            w.initialize()
            state = w.load(w.STATE / "config.json")
            self.assertNotIn("azure", state)
            self.assertFalse(w.use_azure(self.data[0], state))

    def test_no_overwrite(self):
        with patch.object(install, "AGENTS", self.root):
            file = self.root / (install.LABEL + ".login.plist")
            file.write_bytes(plistlib.dumps({"Label": "unrelated"}))
            with self.assertRaisesRegex(ValueError, "unrelated"):
                install.manage(remove=True)
            self.assertTrue(file.is_file())

    def test_configuration_privacy(self):
        settings.CONFIG.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "mode 600"):
            settings.validate()


if __name__ == "__main__":
    unittest.main()
