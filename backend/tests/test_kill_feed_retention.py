import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app.capture import AutoCapture


class KillFeedRetentionTests(unittest.TestCase):
    def test_expired_entries_leave_history_but_remain_in_sidecar(self):
        with TemporaryDirectory() as folder:
            capture = AutoCapture(folder, folder)
            capture._recording_path = str(Path(folder) / "run.mp4")
            capture._recording_monotonic_start = 100.0
            with patch("app.capture.detect_kill_feed") as detector, patch("builtins.print"):
                for index in range(100):
                    capture._observation_at = 100.0 + index / 2
                    detector.return_value = [
                        f"P{index} ELIMINATED X", f"P{index}  eliminated X", "COMMON ELIMINATED X",
                    ]
                    capture._scan_kill_feed({})
                    self.assertLessEqual(len(capture._recent_kill_feed), 31)
                capture._observation_at += 15.0
                detector.return_value = []
                capture._scan_kill_feed({})
            self.assertFalse(capture._recent_kill_feed)
            events = [json.loads(line) for line in Path(capture._recording_path + ".events").read_text().splitlines()]
            self.assertEqual([e["t"] for e in events if e["text"] == "COMMON ELIMINATED X"],
                             [0.0, 15.0, 30.0, 45.0])
            self.assertEqual([e["text"] for e in events if e["text"].startswith("P")],
                             [f"P{i} ELIMINATED X" for i in range(100)])
