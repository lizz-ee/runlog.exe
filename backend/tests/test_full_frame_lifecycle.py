"""Position-independent lifecycle anchors stay bounded, contextual, and fresh."""

import builtins
from copy import deepcopy
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image
from pydantic import ValidationError

from app.capture import AutoCapture
from app.detection import ocr
from app.game_profiles import DEFAULT_LIFECYCLE_CONTEXTS, GameProfile, get_game_profile


class FullFrameAnchorTests(unittest.TestCase):
    def detect(self, text, *, image=None, profile=None):
        image = image or Image.new("RGB", (160, 90), "black")
        result = {"text": text, "lines": [{"text": line} for line in text.splitlines()]}
        with patch.object(ocr, "_WINOCR_AVAILABLE", True), \
             patch.object(ocr, "_winocr_sync", return_value=result) as recognize, \
             patch.object(ocr, "get_game_profile", return_value=profile or get_game_profile()):
            detection = ocr.detect_full_frame_state(image)
        recognize.assert_called_once()
        return detection, recognize.call_args.args[0].size

    def test_moved_prepare_uses_full_window_lines_and_one_bounded_ocr_pass(self):
        for position in ((10, 10), (1800, 900)):
            with self.subTest(position=position):
                lines = [{"text": text, "bounding_rect": {"x": position[0], "y": position[1]}}
                         for text in ("SHELLS VAULT ARMORY FACTIONS", "PREPARE")]
                with patch.object(ocr, "_WINOCR_AVAILABLE", True), \
                     patch.object(ocr, "_winocr_sync", return_value={"lines": lines}) as recognize:
                    result = ocr.detect_full_frame_state(Image.new("RGB", (3840, 2160), "black"))
                self.assertEqual(result["type"], "prepare")
                self.assertEqual(result["method"], "full_frame_anchor")
                self.assertIsNone(result["map_name"])
                self.assertEqual(recognize.call_args.args[0].size, (1920, 1080))
                recognize.assert_called_once()

    def test_uncorroborated_mission_controls_map_cards_and_numbers_abstain(self):
        cases = ("MISSION\nPREPARE", "PERIMETER", "PERIMETER\n5004\n20:05",
                 "SHELLS\nVAULT\nPREPARE TO EXIT", "READY UP\nVAULT\nCREW",
                 "RUN\nPERIMETER", "COMBATANT ELIMINATIONS 19\nRUN TIME 20:05")
        for text in cases:
            with self.subTest(text=text):
                self.assertIsNone(self.detect(text)[0])

    def test_ready_requires_both_loadout_and_crew_context(self):
        self.assertEqual(self.detect("READY_UP\nLOADOUT\nSOLO")[0]["type"], "ready_up")
        self.assertIsNone(self.detect("READY UP\nLOADOUT")[0])
        self.assertIsNone(self.detect("READY UP\nCREW")[0])

    def test_conflicting_valid_state_anchors_abstain(self):
        cases = ("PREPARE\nREADY UP\nSHELLS\nVAULT\nLOADOUT\nCREW",
                 "PREPARE\nSHELLS\nVAULT\nRUN_COMPLETE",
                 "EXFILTRATED\nELIMINATED\nCOMBATANT ELIMINATIONS 1\nCREW REVIVES 0",
                 "PREPARE\nSHELLS\nVAULT\nSIGNAL JAMMED")
        for text in cases:
            with self.subTest(text=text):
                self.assertIsNone(self.detect(text)[0])

    def test_banner_and_hud_require_explicit_anchors_and_outcomes_require_report_context(self):
        self.assertEqual(self.detect("//RUN_COMPLETE")[0]["type"], "endgame")
        self.assertIsNone(self.detect("MISSION RUN COMPLETE TOMORROW")[0])
        self.assertEqual(self.detect("05:00 EXFILS LOADING")[0]["type"], "in_run")
        self.assertIsNone(self.detect("05:00")[0])
        self.assertEqual(self.detect("EXFILTRATED\nCOMBATANT ELIMINATIONS 19\nCREW REVIVES 0")[0]["type"], "exfiltrated")
        self.assertIsNone(self.detect("ELIMINATED")[0])

    def test_full_frame_pass_never_imports_heavy_models(self):
        original_import = builtins.__import__

        def guarded_import(name, *args, **kwargs):
            if name.split(".")[0] in {"torch", "easyocr", "anthropic"}:
                self.fail("Lifecycle fallback attempted a heavy/model import")
            return original_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=guarded_import):
            self.assertEqual(self.detect("PREPARE\nSHELLS\nVAULT")[0]["type"], "prepare")

    def test_old_profiles_keep_defaults_and_context_updates_are_validated(self):
        profile = get_game_profile()
        profile.pop("lifecycle_contexts")
        restored = GameProfile.model_validate(profile).model_dump()
        self.assertEqual(restored["lifecycle_contexts"], DEFAULT_LIFECYCLE_CONTEXTS)
        for contexts in ({"unknown": ["WORD"]}, {"lobby": []}, {"lobby": ["VAULT", "vault"]}):
            with self.subTest(contexts=contexts), self.assertRaises(ValidationError):
                GameProfile.model_validate({**profile, "lifecycle_contexts": contexts})
        updated = GameProfile.model_validate({**profile, "lifecycle_contexts": {"lobby": ["STORAGE", "EQUIPMENT"]}}).model_dump()
        updated["anchors"]["prepare"] = ["EQUIP"]
        self.assertEqual(self.detect("EQUIP\nSTORAGE\nEQUIPMENT", profile=updated)[0]["type"], "prepare")

    def test_loading_labels_disambiguate_damaged_map_names_and_result_captions(self):
        cases = {
            "U IRE MARSH COLONY I RESTRICTED": "DIRE MARSH",
            "U IRE MARSH": None,
            "ELIMINATED PERIMETER I RUN": None,
            "EXFILTRATED DIRE MARSH": None,
            "PERIMETER | RUN": None,
            "PERIMETER OUTPOST": None,
            "PERIMETERS": None,
            "OUTPOST": "OUTPOST",
        }
        image = Image.new("RGB", (800, 100))
        for text, expected in cases.items():
            with self.subTest(text=text), patch.object(ocr, "_ocr_pil", return_value=text):
                result = ocr.detect_game_state({"deploy": image}, "deploy")
                self.assertEqual(result and result["map_name"], expected)

    def test_outcome_banner_is_distinct_from_teammate_killfeed_and_progress_instructions(self):
        cases = (
            ("postgame", ["CREWMATE WAS ELIMINATED"], None),
            ("endgame", ["MISSION PROGRESS RUN COMPLETE REWARD"], None),
            ("postgame", ["ALPHA ELIMINATED BRAVO", "COMBATANT ELIMINATIONS 4"], None),
            ("postgame", ["ELIMINATED", "PERIMETE I RANKED"], "eliminated"),
            ("endgame", ["//RUN", "COMPLETE"], "endgame"),
        )
        image = Image.new("RGB", (800, 100))
        for mode, lines, expected in cases:
            engine_result = {"text": " ".join(lines), "lines": [{"text": line} for line in lines]}
            with self.subTest(lines=lines), patch.object(ocr, "_WINOCR_AVAILABLE", True), \
                 patch.object(ocr, "_winocr_sync", return_value=engine_result):
                result = ocr.detect_game_state({"endgame": image, "deploy": image}, mode)
                self.assertEqual(result and result["type"], expected)


class FullFrameFallbackIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        data = io.BytesIO()
        Image.new("RGB", (640, 360), "black").save(data, "JPEG")
        self.jpeg = data.getvalue()
        self.recorder = SimpleNamespace(
            is_running=True, window_name="Marathon", _frame_lock=threading.Lock(),
            _latest_frame=None, _frame_seq=0, frame_captured_at=0.0, regions_captured_at=100.0,
            request_full_frame=Mock(), set_detection_state=Mock(),
        )
        with patch("app.capture.RustRecorder", return_value=self.recorder), \
             patch("app.capture.AudioSidecarRecorder"):
            self.engine = AutoCapture(self.directory.name + "/recordings", self.directory.name + "/clips")
        self.engine._running = True
        self.engine._broadcast_status = Mock()
        self.clock = 100.0
        clock_patch = patch("app.capture.time.monotonic", side_effect=lambda: self.clock)
        clock_patch.start()
        self.addCleanup(clock_patch.stop)

    def preview(self, seq, captured_at):
        self.recorder._latest_frame = self.jpeg
        self.recorder._frame_seq = seq
        self.recorder.frame_captured_at = captured_at

    def test_missing_stale_and_cooldown_skips_do_not_consume_a_fresh_preview(self):
        with patch("app.capture.detect_full_frame_state", return_value={"type": "prepare", "method": "full_frame_anchor"}) as detect:
            self.assertIsNone(self.engine._full_frame_anchor_fallback())
            self.preview(1, 96.0)
            self.assertIsNone(self.engine._full_frame_anchor_fallback())
            self.assertIsNone(self.engine._last_full_frame_ocr_at)
            self.preview(2, 100.0)
            self.assertEqual(self.engine._full_frame_anchor_fallback()["captured_at"], 100.0)
            self.clock = 101.0
            self.preview(3, 101.0)
            self.assertIsNone(self.engine._full_frame_anchor_fallback())
            self.assertEqual(self.engine._last_full_frame_ocr_seq, 2)
            self.clock = 110.0
            self.preview(4, 110.0)
            self.assertEqual(self.engine._full_frame_anchor_fallback()["captured_at"], 110.0)
        self.assertEqual(detect.call_count, 2)
        self.recorder.request_full_frame.assert_not_called()

    def test_first_static_preview_can_arrive_after_only_region_event_and_timeout(self):
        calls = 0

        def wait(_last_seq, timeout, *, with_timestamp):
            nonlocal calls
            calls += 1
            if calls == 1:
                return {"lobby": self.jpeg}, 1, self.clock
            self.clock = 100.2
            self.preview(1, 100.1)
            return None, 1, self.clock

        self.recorder.wait_for_regions = Mock(side_effect=wait)
        accepted = []

        def handle(result):
            if result:
                accepted.append(result)
                self.engine._running = False

        self.engine._handle_detection = Mock(side_effect=handle)
        with patch("app.capture.perf.set_thread_eco_qos"), \
             patch("app.capture.detect_game_state", return_value=None) as primary, \
             patch("app.capture.detect_full_frame_state", return_value={"type": "prepare", "method": "full_frame_anchor"}) as fallback:
            self.engine._ocr_loop()
        self.assertEqual(calls, 2)
        self.assertEqual(accepted, [{"type": "prepare", "method": "full_frame_anchor", "captured_at": 100.1}])
        self.assertEqual([call.kwargs["scan_mode"] for call in primary.call_args_list], ["lobby"])
        fallback.assert_called_once()
        self.recorder.request_full_frame.assert_not_called()

    def test_full_frame_outcomes_require_two_distinct_fresh_captures_within_fifteen_seconds(self):
        first = {"type": "endgame", "method": "full_frame_anchor", "captured_at": 100.0}
        self.engine._handle_detection(first)
        self.assertIsNone(self.engine._last_detection)
        self.engine._handle_detection(first)
        self.assertIsNone(self.engine._last_detection)
        self.clock = 110.0
        self.engine._handle_detection({**first, "captured_at": 110.0})
        self.assertEqual(self.engine._last_detection, "endgame")
        self.assertEqual(self.engine._last_detection_evidence, {"method": "full_frame_anchor", "captured_at": 110.0})

    def test_region_confirmation_uses_acquisition_time_even_if_new_packet_arrives_during_ocr(self):
        # The same acquisition is presented twice. The recorder has already
        # received a different batch by the time each OCR call finishes.
        count = 0

        def wait(_last_seq, timeout, *, with_timestamp):
            nonlocal count
            count += 1
            if count > 2:
                self.engine._running = False
                return None, count, self.clock
            self.recorder.regions_captured_at = self.clock + count * 0.1
            return {"lobby": self.jpeg}, count, self.clock

        self.recorder.wait_for_regions = wait
        with patch("app.capture.perf.set_thread_eco_qos"), \
             patch("app.capture.detect_game_state", side_effect=lambda *a, **kw: {"type": "endgame"}):
            self.engine._ocr_loop()
        self.assertIsNone(self.engine._last_detection)
        self.assertEqual(self.engine._pending_transition, ("endgame", self.clock))

    def test_deploy_cancel_restores_lobby_crops_and_skips_unused_pixel_decoding(self):
        self.show_phase("deploying", "red")
        self.recorder.set_detection_state.reset_mock()
        self.recorder._latest_frame = None
        count = 0

        def wait(_last_seq, timeout, *, with_timestamp):
            nonlocal count
            count += 1
            if count > 5:
                self.engine._running = False
                return None, count, self.clock
            self.engine._scan_state = "deploy"
            return {"deploy": self.jpeg, "lobby": self.jpeg}, count, self.clock

        def detect(regions, scan_mode):
            # Unopened pixel data still has its source stream available.
            self.assertIsNotNone(regions["lobby"].fp)
            if scan_mode == "lobby":
                return {"type": "prepare"}
            regions["deploy"].load()
            return None

        self.recorder.wait_for_regions = wait
        with patch("app.capture.perf.set_thread_eco_qos"), patch("app.capture.detect_game_state", side_effect=detect):
            self.engine._ocr_loop()
        self.assertEqual(self.engine._scan_state, "lobby")
        self.recorder.set_detection_state.assert_called_once_with("lobby")
        self.assertFalse(self.engine._loadout_frames)

    def test_mixed_roi_and_full_frame_outcomes_keep_five_second_guard(self):
        self.engine._handle_detection({"type": "endgame", "method": "full_frame_anchor", "captured_at": 100.0})
        self.recorder.regions_captured_at = 110.0
        self.engine._handle_detection({"type": "endgame"})
        self.assertIsNone(self.engine._last_detection)

    def start_stats_fixture(self):
        folder = Path(self.engine.clips_dir) / "fixture"
        folder.mkdir()
        manifest = folder / "fixture.stats.json"
        manifest.write_text('{"state":"capturing"}', encoding="utf-8")
        self.engine._recording_path = str(manifest)
        self.engine._capture_kind = "stats"
        self.engine._recording = True
        self.engine._recording_start = 1.0
        self.engine._recording_monotonic_start = 1.0
        self.recorder.set_ocr_fast = Mock()
        self.recorder.set_stats_active = Mock()
        self.engine._get_fresh_frame = Mock(return_value=self.jpeg)
        return manifest

    def play_ticks(self, ticks):
        steps = iter(ticks)

        def wait(last_seq, timeout, *, with_timestamp):
            tick = next(steps, None)
            if tick is None:
                self.engine._running = False
                return None, last_seq, self.clock
            self.clock, detection = tick
            if detection is None:
                return None, last_seq, self.clock
            primary.return_value = {"type": detection}
            return {"deploy": self.jpeg}, last_seq + 1, self.clock

        self.recorder.wait_for_regions = wait
        with patch("app.capture.perf.set_thread_eco_qos"), patch("app.capture.detect_game_state") as primary:
            self.engine._ocr_loop()

    def test_confirmed_complete_times_out_on_static_input(self):
        manifest = self.start_stats_fixture()
        self.play_ticks([(100, "endgame"), (101, "endgame"), (147, None), (200, None)])
        self.assertEqual(json.loads(manifest.read_text())["state"], "complete")
        self.assertEqual(list(self.engine._process_queue.queue), [str(manifest)])
        self.recorder.set_ocr_fast.assert_called_with(False)
        self.assertTrue((manifest.parent / "screenshots" / "endgame.jpg").exists())

    def test_static_gameplay_without_confirmed_result_keeps_run_open(self):
        manifest = self.start_stats_fixture()
        self.play_ticks([(100, "in_run"), (101, "endgame"), (4000, None)])
        self.assertEqual(json.loads(manifest.read_text())["state"], "capturing")
        self.assertTrue(self.engine._process_queue.empty())

    def test_confirmed_outcome_without_complete_banner_finishes_on_static_input(self):
        manifest = self.start_stats_fixture()
        with patch("app.capture.threading.Thread") as worker:
            self.play_ticks([(100, "eliminated"), (101, "eliminated"), (112, None)])
        worker.return_value.start.assert_called_once()
        self.assertEqual(json.loads(manifest.read_text())["state"], "complete")
        self.assertEqual(list(self.engine._process_queue.queue), [str(manifest)])
        self.assertTrue((manifest.parent / "screenshots" / "stats_1.jpg").exists())
        self.recorder.set_ocr_fast.assert_called_with(False)

    def test_watchdog_finishes_confirmed_run_when_ocr_thread_is_busy(self):
        manifest = self.start_stats_fixture()
        self.recorder.available = False
        for observed_at in (99.0, 100.0):
            self.engine._handle_detection({"type": "endgame", "captured_at": observed_at})
        self.clock = 145.0
        self.engine._broadcast_input_health_transition = Mock()
        with patch("app.capture.time.sleep", side_effect=lambda _: setattr(self.engine, "_running", False)):
            self.engine._recorder_watchdog_loop()
        self.assertEqual(json.loads(manifest.read_text())["state"], "complete")
        self.assertEqual(list(self.engine._process_queue.queue), [str(manifest)])

    def test_complete_burst_queues_all_three_result_images_before_deadline(self):
        manifest = self.start_stats_fixture()
        with patch.object(self.engine._evidence_cancel, "wait", return_value=False), \
             patch("app.capture.threading.Thread", side_effect=lambda *, target, daemon: SimpleNamespace(start=target)):
            self.play_ticks([(100, "endgame"), (101, "endgame"), (102, "exfiltrated"),
                             (103, "exfiltrated"), (104, None), (105, None)])
        for number in (1, 2, 3):
            self.assertTrue((manifest.parent / "screenshots" / f"stats_{number}.jpg").exists())
        self.assertEqual(json.loads(manifest.read_text())["state"], "complete")
        self.assertEqual(list(self.engine._process_queue.queue), [str(manifest)])

    def check_replaced_run_during_acquisition(self, kind):
        manifest = self.start_stats_fixture()
        screenshots = manifest.parent / "screenshots"
        screenshots.mkdir()
        old_cancel = self.engine._evidence_cancel
        with patch("app.capture.threading.Thread") as worker:
            self.engine._capture_evidence_burst(str(screenshots), kind)
        self.assertTrue((screenshots / f"{kind}_1.jpg").exists())

        def finish_old_and_start_new():
            self.engine._stop_recording()
            settings = SimpleNamespace(get_config_value=lambda key: "stats" if key == "capture_mode" else None)
            with patch.dict(sys.modules, {"app.api.settings_api": settings, "app.main": SimpleNamespace(get_or_create_session=lambda: 7)}):
                self.engine._start_recording()
            return self.jpeg

        self.engine._get_fresh_frame = Mock(side_effect=finish_old_and_start_new)
        with patch.object(old_cancel, "wait", return_value=False):
            worker.call_args.kwargs["target"]()
        self.assertTrue(old_cancel.is_set())
        self.assertFalse((screenshots / f"{kind}_2.jpg").exists())
        self.assertFalse((screenshots / f"{kind}_3.jpg").exists())
        self.assertFalse(self.engine._stats_burst_finished)
        self.assertIsNone(self.engine._postgame_deadline)
        self.assertEqual(json.loads(manifest.read_text())["state"], "complete")
        self.assertTrue(self.engine._recording)
        self.assertNotEqual(str(manifest), self.engine._recording_path)
        self.engine._get_fresh_frame.assert_called_once()

    def test_delayed_deploy_frame_is_discarded_if_run_changes_during_acquisition(self):
        self.check_replaced_run_during_acquisition("deploy")

    def test_delayed_stats_frame_is_discarded_if_run_changes_during_acquisition(self):
        self.check_replaced_run_during_acquisition("stats")

    def show_phase(self, phase, color):
        data = io.BytesIO()
        Image.new("RGB", (640, 360), color).save(data, "JPEG")
        self.clock += 1
        self.preview(int(self.clock), self.clock)
        self.recorder._latest_frame = self.engine._latest_frame = data.getvalue()
        self.engine._handle_detection({"type": phase, "captured_at": self.clock})
        return data.getvalue()

    def enter_run(self, detection):
        settings = SimpleNamespace(get_config_value=lambda key: "stats" if key == "capture_mode" else None)
        self.recorder.set_stats_active = Mock()
        with patch.dict(sys.modules, {"app.api.settings_api": settings, "app.main": SimpleNamespace(get_or_create_session=lambda: 7)}), \
             patch.object(self.engine, "_capture_evidence_burst"):
            self.engine._handle_detection(detection)
        return Path(self.engine._recording_path).parent / "screenshots"

    def test_previous_process_buffers_are_ignored_and_left_alone(self):
        leftovers = [Path(self.engine.recordings_dir) / f"readyup_buf_{name}.jpg"
                     for name in ("readyup", "1", "face_crop", "character_crop")]
        for path in leftovers:
            path.write_bytes(self.jpeg)
        with patch("app.capture.detect_map_variant", return_value="Night") as chip:
            shots = self.enter_run({"type": "deploy", "map_name": "DIRE MARSH", "map_variant": "Day"})
        self.assertEqual(json.loads((shots / "metadata.json").read_text())["map_variant"], "Day")
        chip.assert_not_called()
        self.assertEqual(list(shots.glob("*.jpg")), [])
        self.assertTrue(all(path.read_bytes() == self.jpeg for path in leftovers))

    def test_canceled_attempt_cannot_supply_shell_or_contract_to_next_run(self):
        self.show_phase("deploying", "red")
        self.engine._handle_detection({"type": "prepare", "captured_at": self.clock})
        # A new phase crop can arrive before the preview for the new attempt.
        self.clock += 1
        self.engine._handle_detection({"type": "ready_up", "captured_at": self.clock})
        with patch("app.capture.detect_map_variant", return_value="Night") as chip:
            shots = self.enter_run({"type": "deploy", "map_name": "DIRE MARSH", "map_variant": "Day"})
        chip.assert_not_called()
        self.assertFalse((shots / "face_crop.jpg").exists())
        self.assertFalse((shots / "deploying.jpg").exists())
        self.assertFalse((shots / "readyup.jpg").exists())

    def test_repeated_ready_up_has_no_disk_writes_or_preview_decodes(self):
        with patch("app.capture.Image.open", wraps=Image.open) as decode:
            self.show_phase("ready_up", "blue")
            for _ in range(4):
                self.engine._handle_detection({"type": "ready_up", "captured_at": self.clock})
        decode.assert_not_called()
        self.assertEqual(list(Path(self.engine.recordings_dir).iterdir()), [])
        self.assertEqual(len(self.engine._loadout_frames), 1)

    def test_deploy_transfers_current_phase_chain_and_uses_latest_chip(self):
        frames = {name: self.show_phase(phase, color) for name, phase, color in
                  (("readyup", "ready_up", "red"), ("run", "run", "green"), ("deploying", "deploying", "blue"))}
        with patch("app.capture.detect_map_variant", side_effect=lambda img: "Night" if img.getpixel((0, 0))[2] > 240 else "Day"):
            shots = self.enter_run({"type": "deploy", "map_name": "DIRE MARSH", "map_variant": "Day"})
        self.assertEqual(json.loads((shots / "metadata.json").read_text())["map_variant"], "Night")
        for name, data in frames.items():
            self.assertEqual((shots / f"{name}.jpg").read_bytes(), data)
            self.assertTrue((shots / f"{name}_crop.jpg").is_file())
        self.assertTrue((shots / "character_crop.jpg").is_file())
        self.assertTrue((shots / "face_crop.jpg").is_file())

    def test_late_attach_keeps_only_current_attempt_after_phase_returns_to_ready(self):
        self.show_phase("deploying", "red")
        current = self.show_phase("ready_up", "blue")
        shots = self.enter_run({"type": "in_run"})
        self.assertTrue(json.loads((shots / "metadata.json").read_text())["late_attach"])
        self.assertEqual((shots / "readyup.jpg").read_bytes(), current)
        self.assertFalse((shots / "deploying.jpg").is_file())

    def test_ocr_result_that_finishes_after_preview_expires_is_discarded(self):
        self.preview(1, 100.0)

        def slow(_image):
            self.clock = 104.0
            return {"type": "prepare", "method": "full_frame_anchor"}

        with patch("app.capture.detect_full_frame_state", side_effect=slow):
            self.assertIsNone(self.engine._full_frame_anchor_fallback())


if __name__ == "__main__":
    unittest.main()
