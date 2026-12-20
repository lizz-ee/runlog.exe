"""Use test-owned local processes to exercise prompt dispatch, without any external service."""
from concurrent.futures import ThreadPoolExecutor
import os
from collections import Counter
import json
import queue
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from app import cli_registry
from app import video_processor
from app.processing_control import ProcessingCancelled, processing_work


class CliPauseAdmissionTests(unittest.TestCase):
    def test_parallel_calls_keep_finished_sibling_and_hold_followup_until_resume(self):
        gate, parked, resume = threading.Event(), threading.Event(), threading.Event()
        loaded = threading.Event()
        counts = Counter()
        def checkpoint():
            if gate.is_set():
                parked.set()
                self.assertTrue(resume.wait(5))
        def fake_cli(cmd, timeout, label, *, child_guard=None):
            if "Loadout" in label:
                counts["loadout"] += 1
                loaded.set()
                return json.dumps({"map_name":"Outpost"})
            if "Shell" in label:
                counts["shell"] += 1
                if counts["shell"] == 1:
                    self.assertTrue(loaded.wait(5))
                    gate.set()
                    self.assertTrue(child_guard())
                    raise cli_registry.Interrupted("simulated interrupted child")
                return json.dumps({"shell_name":"Rook"})
            self.assertFalse(gate.is_set())
            counts["stats"] += 1
            return json.dumps({"runner_eliminations":0})

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            for file in ("readyup.jpg", "character_crop.jpg", "stats_1.jpg"):
                (root/file).touch()  # Prompt input names only; fake_cli never opens them.
            def process():
                with processing_work(checkpoint, gate.is_set):
                    return video_processor._analyze_with_screenshots(str(root/"deploy.jpg"),
                                                                    str(root/"readyup.jpg"), str(root))
            with patch.object(video_processor.ai_client, "find_cli", return_value="fake"), \
                 patch("app.api.settings_api.get_config_value", return_value=False), \
                 patch.object(video_processor, "_run_claude_cli", side_effect=fake_cli), ThreadPoolExecutor(1) as pool:
                worker = pool.submit(process)
                try:
                    self.assertTrue(parked.wait(5))
                    self.assertEqual(counts, {"loadout":1, "shell":1})
                finally:
                    gate.clear()
                    resume.set()
                output = worker.result(timeout=5)
            self.assertEqual(counts, {"loadout":1, "shell":2, "stats":1})
            self.assertEqual(output["map_name"], "Outpost")
            self.assertEqual(output["shell_name"], "Rook")

    def test_abort_during_spawn_cannot_miss_registering_child(self):
        launching = threading.Event()
        release_spawn = threading.Event()
        gate = threading.Event()
        launched = []
        real_popen = subprocess.Popen
        abort_lane = threading.local()
        observations = queue.Queue()

        class RegistryLock:
            def __init__(self):
                self.inner = threading.Lock()

            def __enter__(self):
                if getattr(abort_lane, "measure", False):
                    abort_lane.measure = False
                    acquired = self.inner.acquire(blocking=False)
                    observations.put(not acquired)
                    if acquired:
                        return
                self.inner.acquire()

            def __exit__(self, *args):
                self.inner.release()

        def observe(cmd, *args, **kwargs):
            if cmd[0] != sys.executable:
                return real_popen(cmd, *args, **kwargs)
            launching.set()
            self.assertTrue(release_spawn.wait(3))
            child = real_popen(cmd, *args, **kwargs)
            launched.append(child)
            return child

        def abort():
            abort_lane.measure = True
            cli_registry.abort_all()

        with patch.object(subprocess, "Popen", observe), patch.object(cli_registry, "_lock", RegistryLock()), ThreadPoolExecutor(2) as pool:
            job = pool.submit(cli_registry.run_command, [sys.executable, "-c", "import time; time.sleep(10)"],
                              timeout=6, env=os.environ.copy(), child_guard=gate.is_set)
            try:
                self.assertTrue(launching.wait(3))
                gate.set()
                aborted = pool.submit(abort)
                self.assertTrue(observations.get(timeout=3), "Abort scanned the registry before the child was registered")
            finally:
                release_spawn.set()
            aborted.result(timeout=5)
            with self.assertRaises(cli_registry.Interrupted):
                job.result(timeout=5)
        self.assertEqual(len(launched), 1)
        self.assertIsNotNone(launched[0].poll())
        self.assertNotIn(launched[0], cli_registry._live)
        self.assertNotIn(launched[0], cli_registry._interrupted)

    def test_cancel_while_parked_does_not_dispatch_a_retry(self):
        gate = threading.Event()
        parked = threading.Event()
        cancel = threading.Event()
        def checkpoint():
            if gate.is_set():
                parked.set()
                self.assertTrue(cancel.wait(5))
                raise ProcessingCancelled()
        with TemporaryDirectory() as temporary:
            marker = Path(temporary) / "attempts"
            script = ("import pathlib,sys,time\np=pathlib.Path(sys.argv[1])\n"
                      "with p.open('a') as f: f.write('1')\n"
                      "p.with_suffix('.ready').touch()\ntime.sleep(10)")
            def run():
                with processing_work(checkpoint, gate.is_set):
                    cli_registry.run_command([sys.executable, "-c", script, str(marker)], timeout=6, env=os.environ.copy())
            with ThreadPoolExecutor(1) as pool:
                future = pool.submit(run)
                try:
                    for _ in range(300):
                        if marker.with_suffix(".ready").exists(): break
                        gate.wait(.01)
                    self.assertTrue(marker.with_suffix(".ready").exists())
                    gate.set()
                    self.assertTrue(parked.wait(5))
                finally:
                    cancel.set()
                with self.assertRaises(ProcessingCancelled):
                    future.result(timeout=5)
            self.assertEqual(marker.read_text(), "1")
