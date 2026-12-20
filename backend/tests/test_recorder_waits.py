import json
import os
import subprocess
import sys
import unittest
from uuid import uuid4
from types import SimpleNamespace
from unittest.mock import patch

from app.rust_recorder import RustRecorder, _find_recorder_exe


class Clock:
    def __init__(self):
        self.now = 100.0

    def monotonic(self):
        return self.now


class Event:
    def __init__(self, clock, on_wait=None, on_clear=None):
        self.clock = clock
        self.on_wait = on_wait
        self.on_clear = on_clear
        self.waits = []

    def clear(self):
        if self.on_clear:
            self.on_clear()

    def wait(self, timeout):
        self.waits.append(timeout)
        if self.on_wait:
            self.on_wait(timeout)
        else:
            self.clock.now += timeout


class RecorderWaitTests(unittest.TestCase):
    def wait(self, event, getter, last_seq, timeout=1.0):
        with patch("app.rust_recorder.time.monotonic", event.clock.monotonic):
            return RustRecorder._wait_for_update(event, getter, last_seq, timeout)

    def test_empty_initial_sequence_waits_instead_of_spinning(self):
        event = Event(Clock())
        self.assertEqual(self.wait(event, lambda: (None, 0), -1), (None, 0))
        self.assertEqual(event.waits, [1.0])

    def test_payload_after_wait_keeps_actual_nonzero_sequence(self):
        clock = Clock()
        state = [None, 0]
        def arrive(_timeout):
            clock.now += 0.1
            state[:] = [b"jpeg", 9]
        event = Event(clock, on_wait=arrive)
        self.assertEqual(self.wait(event, lambda: tuple(state), -1), (b"jpeg", 9))
        self.assertEqual(event.waits, [1.0])

    def test_empty_spurious_wakeup_uses_remaining_original_timeout(self):
        clock = Clock()
        def wake(timeout):
            clock.now += 0.25 if not advanced[0] else timeout
            advanced[0] = True
        advanced = [False]
        event = Event(clock, on_wait=wake)
        self.assertEqual(self.wait(event, lambda: (None, 0), -1), (None, 0))
        self.assertEqual(event.waits, [1.0, 0.75])
        self.assertEqual(clock.now, 101.0)

    def test_update_during_clear_is_observed_without_lost_wakeup(self):
        state = [None, 0]
        event = Event(Clock(), on_clear=lambda: state.__setitem__(slice(None), [b"frame", 4]))
        self.assertEqual(self.wait(event, lambda: tuple(state), -1), (b"frame", 4))
        self.assertEqual(event.waits, [])

    def test_unchanged_existing_payload_waits_for_new_sequence(self):
        clock = Clock()
        state = [b"old", 7]
        def arrive(_timeout):
            state[:] = [b"new", 8]
            clock.now += 0.2
        event = Event(clock, on_wait=arrive)
        self.assertEqual(self.wait(event, lambda: tuple(state), 7), (b"new", 8))
        self.assertEqual(event.waits, [1.0])

    def test_available_payload_returns_its_original_sequence_immediately(self):
        event = Event(Clock())
        self.assertEqual(self.wait(event, lambda: (b"available", 12), 11), (b"available", 12))
        self.assertEqual(event.waits, [])


@unittest.skipUnless(sys.platform == "win32", "requires the Windows recorder")
class RecorderDiscoveryExitTests(unittest.TestCase):
    def test_quit_and_eof_release_discovery_without_a_game(self):
        binary = _find_recorder_exe()
        if not binary:
            self.skipTest("build the native recorder to exercise discovery")
        target = "runlog-test-" + uuid4().hex
        profile = {"regions": {}, "window_titles": [target], "process_names": [target + ".exe"]}
        env = dict(os.environ, RUNLOG_GAME_PROFILE=json.dumps(profile))
        for command in ("quit", "eof"):
            with self.subTest(command=command), subprocess.Popen(
                [binary], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=env, creationflags=subprocess.CREATE_NO_WINDOW,
            ) as proc:
                try:
                    if command == "eof":
                        proc.stdin.close()
                    else:
                        proc.stdin.write(b'{"cmd":"start","path":"unused.mp4"}\n{"cmd":"quit"}\n')
                        proc.stdin.flush()  # keep the pipe open to verify quit itself
                    self.assertEqual(proc.wait(timeout=1.5), 0)
                    self.assertEqual(proc.stdout.read(), b"")  # no capture or profile errors
                finally:
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait(timeout=3)


class RecorderSpawnTests(unittest.TestCase):
    def check_flags(self, os_name, expected):
        modules = {
            "app.game_profiles": SimpleNamespace(get_game_profile=lambda: {"game_id": "marathon"}),
            "app.api.settings_api": SimpleNamespace(get_config_value=lambda _key: None),
        }
        with patch.dict(sys.modules, modules), patch("app.rust_recorder._find_recorder_exe", return_value="recorder.exe"), \
                patch("app.rust_recorder.os", SimpleNamespace(name=os_name, environ={})), \
                patch.object(subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True), \
                patch("app.rust_recorder.subprocess.Popen") as spawn, patch("app.rust_recorder.threading.Thread"):
            self.assertTrue(RustRecorder().start())
            self.assertEqual(spawn.call_args.kwargs["creationflags"], expected)

    def test_windows_native_child_has_no_console(self):
        self.check_flags("nt", 0x08000000)

    def test_non_windows_native_child_keeps_default_flags(self):
        self.check_flags("posix", 0)


if __name__ == "__main__":
    unittest.main()
