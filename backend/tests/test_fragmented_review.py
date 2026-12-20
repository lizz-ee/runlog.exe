"""Guarded streaming can stop a blocked packet write and replay its entire input."""
from fractions import Fraction
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
import unittest

from app import fragmented_review as fragments, highlight_media as media
from app.alpha import sparse_decode as sparse
from app.processing_control import ProcessingCancelled, processing_work


class FragmentedReviewTests(unittest.TestCase):
    def test_incomplete_packet_input_rejects_even_a_successful_child(self):
        def truncated(pipe, stopped):
            pipe.write(b"partial")
            raise ValueError("Short source")
        with processing_work(lambda:None, lambda:False), self.assertRaisesRegex(RuntimeError, "complete review"):
            media.run_media([sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
                            timeout=6, input_producer=truncated)
        self.assertFalse(any(t.name == "review-packet-reader" for t in threading.enumerate()))

    def test_match_reaps_feeder_before_park_and_restarts_or_dismisses(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel), TemporaryDirectory() as tmp:
                root = Path(tmp)
                marker = root / "reading"
                script = ("import hashlib,sys,time; from pathlib import Path; "
                          "data=sys.stdin.buffer.read(128); p=Path(sys.argv[1]); first=not p.exists(); p.touch(); "
                          "time.sleep(3 if first else 0); print(hashlib.sha256(data+sys.stdin.buffer.read()).hexdigest())")
                chunk = b"data" * 16384
                stop, parked, resume = threading.Event(), threading.Event(), threading.Event()
                attempts, results, errors = [], [], []
                def producer(pipe, stopped):
                    attempts.append(True)
                    for _ in range(32):
                        if stopped.is_set():
                            return
                        pipe.write(chunk)
                def checkpoint():
                    if stop.is_set():
                        parked.set()
                        if not resume.wait(10):
                            raise RuntimeError("Test worker was never released")
                        if cancel:
                            raise ProcessingCancelled()
                def work():
                    try:
                        with processing_work(checkpoint, stop.is_set):
                            result = media.run_media([sys.executable,"-c",script,str(marker)],
                                                     timeout=8, input_producer=producer)
                            result.check_returncode()
                            results.append(result.stdout.decode().strip())
                    except BaseException as e:
                        errors.append(type(e))
                runner = threading.Thread(target=work)
                runner.start()
                try:
                    until = time.monotonic() + 5
                    while not marker.exists() and time.monotonic() < until:
                        time.sleep(.01)
                    self.assertTrue(marker.exists())
                    stop.set()
                    self.assertTrue(parked.wait(3))
                    self.assertFalse(any(t.name == "review-packet-reader" for t in threading.enumerate()))
                finally:
                    stop.clear()
                    resume.set()
                    runner.join(8)
                self.assertFalse(runner.is_alive())
                self.assertEqual(len(attempts), 1 if cancel else 2)
                self.assertEqual(errors, [ProcessingCancelled] if cancel else [])
                self.assertEqual(results, [] if cancel else [hashlib.sha256(chunk*32).hexdigest()])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "media tools required")
    def test_synthesized_fragments_retain_both_original_output_clocks(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            source=root/"closed.mp4"
            base=["ffmpeg","-nostdin","-hide_banner","-v","error","-threads","1","-filter_complex_threads","1"]
            subprocess.run([*base,"-f","lavfi","-i","testsrc2=size=96x64:rate=24:duration=18",
                            "-vf","select='not(between(t,8.0,8.3))'","-fps_mode","vfr","-threads","1",
                            "-c:v","libx264","-bf","0","-g","24","-sc_threshold","0",str(source)],
                           check=True,capture_output=True,timeout=15)
            window=sparse.read_window(source,4)
            required=window.plan(4,16,2,6,.375)
            self.assertIsNotNone(required)
            header=fragments.initialization(source,window.time_base)
            self.assertTrue(header)
            frames=[p for p in window.pts if 4 <= p*window.time_base < 16][::8]
            producer=fragments.AdaptivePackets(source,header,window,required,frames,4,16,root,
                                               SimpleNamespace(committed=[],results={}),lambda *_:[])
            graph=("[0:v]split[h][s];[h]fps=1,trim=start_pts=4:end_pts=16,setpts=PTS-STARTPTS[hud];"
                   "[s]fps=0.375,trim=start_pts=2:end_pts=6,setpts=PTS-STARTPTS[tiles]")
            for tag,inputs,feed in (("online",producer.input_args,producer),("continuous",["-copyts","-i",str(source)],None)):
                cmd=[*base,*inputs,"-filter_complex",graph,"-map","[hud]","-threads","1","-f","framemd5",
                     str(root/(tag+"-hud")),"-map","[tiles]","-threads","1","-f","framemd5",str(root/(tag+"-tiles"))]
                with processing_work(lambda:None,lambda:False):
                    media.run_media(cmd,timeout=15,input_producer=feed).check_returncode()
            self.assertTrue(producer.output_ticks)
            for tag in ("-hud","-tiles"):
                self.assertEqual((root/("online"+tag)).read_bytes(),(root/("continuous"+tag)).read_bytes())
