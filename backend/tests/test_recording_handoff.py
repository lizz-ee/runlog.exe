"""Capture cues that arrive before the previous scorecard finishes saving."""
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from PIL import Image

from app.capture import AutoCapture
from app.detection import ocr


class RecordingHandoffTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        self.capture = AutoCapture(str(root / "raw"), str(root / "clips"))
        self.capture._running = True
        self.capture._recording = True
        self.capture._scan_state = "postgame"
        self.capture._postgame_deadline = time.monotonic() + 10
        self.stops = []
        self.starts = []

    def finish(self, failure_reason=None):
        self.stops.append(self.capture._starting_capture)
        self.capture._evidence_cancel.set()
        self.capture._recording = False
        self.capture._postgame_deadline = None
        self.capture._scan_state = "lobby"
        self.capture._recording_path = None

    def start(self):
        self.starts.append(self.capture._starting_capture)
        self.capture._recording = True
        self.capture._postgame_deadline = None

    def test_loading_card_consumed_once_across_postgame_handoff(self):
        event = {"type": "deploy", "map_name": "OUTPOST", "text": "OUTPOST | UESC COLONY | RESTRICTED"}
        self.capture._recorder.resource_restart_pending = True
        gap_gates = []
        def close_with_recycle_pending(failure_reason=None):
            self.finish(failure_reason)
            self.capture._maybe_restart_idle_recorder()
            gap_gates.append(self.capture._processing_gate_active())
        with patch.object(self.capture._recorder, "stop") as recycle, \
             patch.object(self.capture, "_stop_recording_locked", side_effect=close_with_recycle_pending), \
             patch.object(self.capture, "_start_recording_locked", side_effect=self.start):
            self.capture._handle_detection(event)
            self.capture._handle_detection(event)
        recycle.assert_not_called()
        self.assertTrue(self.capture._recorder.resource_restart_pending)
        self.assertEqual(gap_gates, [True])
        self.assertEqual(self.stops, [True])
        self.assertEqual(self.starts, [True])
        self.assertFalse(self.capture._starting_capture)
        self.assertEqual(self.capture._scan_state, "endgame")

    def test_ready_up_belongs_to_the_following_run(self):
        observed = time.monotonic()
        with patch.object(self.capture, "_stop_recording_locked", side_effect=self.finish):
            self.capture._handle_detection({"type": "ready_up", "captured_at": observed})
        self.assertEqual(self.stops, [False])
        self.assertEqual(self.capture._scan_state, "deploy")
        self.assertEqual(self.capture._loadout_phase, "ready_up")
        self.assertEqual(self.capture._loadout_floor, observed)

    def test_single_new_map_packet_on_previous_runs_deadline_is_not_discarded(self):
        self.capture._postgame_deadline = time.monotonic()-1
        frame = io.BytesIO()
        Image.new("RGB", (100, 100)).save(frame, "JPEG")
        sent = False
        def next_packet(*args, **kwargs):
            nonlocal sent
            if sent:
                self.capture._running = False
                return None, 1, time.monotonic()
            sent = True
            self.capture._scan_state = "postgame"
            return {"deploy":frame.getvalue()}, 1, time.monotonic()
        cue = {"type":"deploy","map_name":"OUTPOST","text":"OUTPOST COLONY RESTRICTED"}
        with patch.object(self.capture._recorder, "wait_for_regions", side_effect=next_packet), \
             patch("app.capture.detect_game_state", return_value=cue), \
             patch.object(self.capture, "_stop_recording_locked", side_effect=self.finish), \
             patch.object(self.capture, "_start_recording_locked", side_effect=self.start):
            self.capture._ocr_loop()
        self.assertEqual((self.stops,self.starts), ([True],[True]))

    def test_helper_unavailable_on_first_card_still_accepts_next_acquisition(self):
        self.capture._recording = False
        self.capture._scan_state = "deploy"
        cue = {"type":"deploy", "map_name":"PERIMETER"}
        with patch.object(self.capture, "_start_recording_locked"):
            self.capture._handle_detection(cue)
        self.assertEqual(self.capture._scan_state, "deploy")
        with patch.object(self.capture, "_start_recording_locked", side_effect=self.start):
            self.capture._handle_detection(cue)
        self.assertTrue(self.capture._recording)
        self.assertEqual(self.capture._scan_state, "endgame")

    def test_map_name_or_run_word_on_result_screen_cannot_roll_over(self):
        with patch.object(self.capture, "_stop_recording_locked", side_effect=self.finish):
            self.capture._handle_detection({"type": "run", "text": "RUN"})
            self.capture._handle_detection({"type": "deploy", "map_name": "OUTPOST", "text": "OUTPOST"})
        self.assertFalse(self.stops)
        self.assertTrue(self.capture._recording)

    def test_unexpected_loading_card_requires_labels_and_an_unambiguous_map(self):
        image = Image.new("RGB", (100, 100))
        for mode in ("lobby", "postgame"):
            for text, expected in [
                ("PERIMETER TCIU UESC COLONY RESTRICTED", "deploy"),
                ("OUTPOST", None), ("DIRE MARSH COLONY", None),
                ("OUTPOST DIRE MARSH COLONY RESTRICTED", None),
                ("RUN COMPLETE\nOUTPOST COLONY RESTRICTED", None),
                ("OUTPOST COLONY RESTRICTED\nINVENTORY VALUE\nRUN TIME", None),
                ("EXFILTRATED\nOUTPOST | RUN\nCOLONY RESTRICTED", "exfiltrated" if mode=="postgame" else None),
            ]:
                with self.subTest(mode=mode, text=text), patch.object(ocr, "_ocr_pil", return_value=text):
                    result = ocr.detect_game_state({"deploy": image}, scan_mode=mode)
                self.assertEqual(result and result["type"], expected)

    def test_shifted_loading_card_uses_one_full_frame_pass(self):
        text = "DIRE MARSH\nTCIV UESC COLONY RESTRICTED\nNIGHT RANKED"
        image = Image.new("RGB", (160, 90))
        with patch.object(ocr, "_WINOCR_AVAILABLE", True), patch.object(
            ocr, "_winocr_sync", return_value={"text":text}
        ) as read:
            result = ocr.detect_full_frame_state(image)
            read.assert_called_once()
        self.assertEqual((result["type"], result["map_name"], result["map_variant"], result["is_ranked"]),
                         ("deploy", "DIRE MARSH", "Night", True))
        with patch.object(ocr, "_WINOCR_AVAILABLE", True), patch.object(
            ocr, "_winocr_sync", return_value={"text":text+"\nPREPARE\nVAULT\nSHELLS"}
        ):
            self.assertIsNone(ocr.detect_full_frame_state(image))
