"""Offline tests for cold model sharing and disposal. No pretrained weights are loaded."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np
from app.alpha import easyocr_worker as worker, ocr_pipeline as ocr
from app.processing_control import ProcessingCancelled, processing_work


def wait_for(test, timeout=5):
    until = time.monotonic() + timeout
    while not test():
        if time.monotonic() >= until:
            raise AssertionError("Timed out waiting for owned worker")
        time.sleep(.01)


class DirectReaderTests(unittest.TestCase):
    def test_two_direct_cold_readers_share_successful_initialization_and_retry_failures(self):
        first, release, contended = (threading.Event() for _ in range(3))
        model = object()

        def construct(*args, **kwargs):
            first.set()
            self.assertTrue(release.wait(5))
            return model

        real_lock = threading.Lock()
        def acquire(timeout):
            if real_lock.locked():
                contended.set()
            return real_lock.acquire(timeout=timeout)

        reader = Mock(side_effect=OSError("model unavailable"))
        with patch.object(ocr, "_easyocr_reader", None), \
             patch.object(ocr, "_easyocr_init_lock", SimpleNamespace(acquire=acquire, release=real_lock.release)), \
             patch.dict(sys.modules, {"easyocr": SimpleNamespace(Reader=reader)}):
            with self.assertRaises(OSError):
                ocr._get_easyocr()
            reader.side_effect = construct
            with ThreadPoolExecutor(2) as pool:
                left = pool.submit(ocr._get_easyocr)
                try:
                    self.assertTrue(first.wait(5))
                    right = pool.submit(ocr._get_easyocr)
                    self.assertTrue(contended.wait(5))
                finally:
                    release.set()
                self.assertIs(left.result(timeout=5), model)
                self.assertIs(right.result(timeout=5), model)
            self.assertEqual(reader.call_count, 2)  # one failed, then one successful constructor


class ManagedReaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.child_script = self.folder/"reader.py"
        self.child_script.write_text(
            "import json,hashlib,os,struct,sys,time\n"
            "src=sys.stdin.buffer; dst=sys.stdout.buffer\n"
            "while header:=src.read(8):\n"
            " height,width=struct.unpack('<II',header); pixels=src.read(height*width)\n"
            " if pixels[0]==99: os._exit(7)\n"
            " if pixels[0]==98: time.sleep(20)\n"
            " dst.write(json.dumps({'readings':[[hashlib.sha256(pixels).hexdigest(),1.0]]}).encode()+b'\\n'); dst.flush()\n"
        )
        self.children = []
        self.popen = subprocess.Popen
        self.addCleanup(self.reap)

    def reap(self):
        worker.release()
        wait_for(lambda: worker._session is None)
        self.assertTrue(all(p.poll() is not None for p in self.children))

    def launch(self, cmd, **kw):
        cmd = [*cmd[:3], str(self.child_script)]
        proc = self.popen(cmd, **kw)
        self.children.append(proc)
        return proc

    def test_shared_reader_preserves_pixels_expires_and_recovers_from_unexpected_exit(self):
        image = np.arange(12, dtype=np.uint8).reshape(3,4)[:, ::2]
        expected = [[hashlib.sha256(image.tobytes()).hexdigest(),1.0]]
        with patch.object(subprocess, "Popen", self.launch), patch.object(worker, "_IDLE_SECONDS", .4):
            with ThreadPoolExecutor(2) as pool:
                reads = [pool.submit(worker.readtext, image) for _ in range(2)]
                self.assertEqual([f.result(timeout=5) for f in reads], [expected, expected])
            self.assertEqual(len(self.children), 1)
            wait_for(lambda: self.children[0].poll() is not None)
            with self.assertRaisesRegex(RuntimeError, "exited without a response"):
                worker.readtext(np.full((2,3), 99, dtype=np.uint8))
            self.assertEqual(worker.readtext(image), expected)
            self.assertEqual(len(self.children),3)

    def test_release_can_interrupt_a_pending_spawn_without_blocking_capture(self):
        gate, launching, permit_spawn, parked, cancel = (threading.Event() for _ in range(5))
        def delayed(cmd, **kw):
            launching.set()
            self.assertTrue(permit_spawn.wait(5))
            return self.launch(cmd, **kw)
        def boundary():
            if gate.is_set():
                parked.set()
                self.assertTrue(cancel.wait(5))
                raise ProcessingCancelled()
        def read():
            with processing_work(boundary, gate.is_set):
                return worker.readtext(np.full((2,2),98,dtype=np.uint8))
        with patch.object(subprocess, "Popen", delayed), ThreadPoolExecutor(2) as pool:
            attempted = pool.submit(read)
            try:
                self.assertTrue(launching.wait(5))
                gate.set()
                pool.submit(worker.release).result(timeout=1)
                permit_spawn.set()
                self.assertTrue(parked.wait(5))
                wait_for(lambda: worker._session is None)
                self.assertEqual(len(self.children), 1)
                self.assertIsNotNone(self.children[0].poll())
            finally:
                permit_spawn.set()
                cancel.set()
            with self.assertRaises(ProcessingCancelled):
                attempted.result(timeout=5)

    def test_unresponsive_reader_is_reaped_and_next_request_can_recover(self):
        with patch.object(subprocess, "Popen", self.launch), patch.object(worker, "_READ_SECONDS", .5):
            with self.assertRaisesRegex(RuntimeError, "Offline OCR timed out"):
                worker.readtext(np.full((2,2),98,dtype=np.uint8))
            self.assertIsNotNone(self.children[0].poll())
            self.assertTrue(worker.readtext(np.zeros((2,2),dtype=np.uint8)))
            self.assertEqual(len(self.children),2)

    def test_real_worker_exits_on_parent_pipe_eof_without_loading_the_model(self):
        with self.popen([sys.executable, "-B", "-s", worker.__file__], stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            proc.stdin.close()
            self.assertEqual(proc.wait(timeout=5),0)
