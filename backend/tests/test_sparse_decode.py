"""The LOW decoder may drop only GOP tails that cannot supply a requested sample."""
from fractions import Fraction
from io import BytesIO
import math
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.alpha import sparse_decode as sparse
from app import review_samples as review


class SparseDecodeTests(unittest.TestCase):
    def test_strict_bin_ties_include_one_decoder_guard_at_truncated_gop_boundary(self):
        pts = list(range(0, 601, 10))
        keys = {i: (i, 1) for i in range(0, len(pts), 10)}
        window = sparse.PacketWindow(pts, [], [], [], Fraction(1,100), keys, 610, True, "hevc")
        plan = window.plan(0, 4, 0, 0, 1, (.2,))
        # The picture exactly on the final half-second closes that bin.
        self.assertEqual(plan.selected_pts, (0,20,40,50,140,150,240,250,340,350,360))
        kept = {pts[i] for first, last in plan.ranges for i in range(first, last + 1)}
        self.assertNotIn(60, kept)
        self.assertIn(20, kept)
        self.assertIn(350, kept)

    def test_open_gop_key_flags_are_insufficient(self):
        def key(payload):
            return BytesIO(len(payload).to_bytes(4, "big") + payload)
        for nal, closed in ((19, True), (20, True), (21, False), (1, False)):
            with self.subTest(nal=nal):
                self.assertEqual(sparse._is_closed_idr(key(bytes((nal << 1, 1))), 0, 6, True), closed)
        self.assertFalse(sparse._is_closed_idr(key(b"\x26\x01"), 0, 5, True))

    def test_repeated_timestamps_open_windows_and_dense_plans_fall_back(self):
        pts = list(range(100, 150))
        self.assertIsNone(sparse._ranges(pts, [0], Fraction(1, 10), 0, 4, 0, 2, .5, False, ()))
        self.assertIsNone(sparse._ranges(pts, [0], Fraction(1, 10), 10, 20, 5, 10, .5, False, ()))
        self.assertIsNone(sparse._ranges(list(range(50)), [0], Fraction(1, 10), 0, 5, 0, 1, .2, True, ()))
        packet = "packet|pts=0|dts=0|duration=1|size=12|pos=123|flags=K__"
        output = f"{packet}\n{packet}\nstream|codec_name=hevc\n"
        with patch.object(sparse, "run_media", return_value=subprocess.CompletedProcess([], 0, output, "")):
            self.assertIsNone(sparse.read_window("unneeded.mp4", 0))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "media tools required")
    def test_real_vfr_sequence_and_duration_keep_both_sampling_clocks(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "runner's spaced file [1].mp4"
            ff = ["ffmpeg", "-nostdin", "-y", "-v", "error", "-threads", "1", "-filter_complex_threads", "1"]
            subprocess.run([*ff, "-f", "lavfi", "-i", "testsrc2=size=96x64:rate=24:duration=18",
                            "-vf", "select='not(between(t,8.0,8.3))'", "-fps_mode", "vfr",
                            "-c:v", "libx264", "-threads", "1", "-g", "24", "-keyint_min", "24",
                            "-sc_threshold", "0", "-bf", "0", str(source)], check=True, capture_output=True)
            rate = .375
            first, end = math.ceil(4*rate), math.ceil(16*rate)
            plan = sparse.read_window(source, 4).plan(4, 16, first, end, rate)
            self.assertIsNotNone(plan)
            candidate = plan.input_args(source, root)
            self.assertNotIn(source.name, (root / "slices.ffconcat").read_text())
            graph = (f"[0:v]split[h][p];[h]fps=1,trim=start_pts=4:end_pts=16,setpts=PTS-STARTPTS[hud];"
                     f"[p]fps={rate},trim=start_pts={first}:end_pts={end},setpts=PTS-STARTPTS,scale=64:-1[tiles]")
            for tag, inputs in (("sparse",candidate), ("full", ["-copyts", "-i", str(source)])):
                subprocess.run([*ff, *inputs, "-filter_complex", graph,
                                "-map", "[hud]", "-threads", "1", "-f", "framemd5", str(root / (tag+"-hud")),
                                "-map", "[tiles]", "-threads", "1", "-f", "framemd5", str(root / (tag+"-tiles"))],
                               check=True, capture_output=True)
            for branch in ("-hud", "-tiles"):
                self.assertEqual((root / ("full"+branch)).read_bytes(), (root / ("sparse"+branch)).read_bytes())

    def test_failed_sparse_child_retries_same_batch_and_removes_partial_outputs(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            calls = []
            candidate = review.ReviewSamples()
            candidate.duration = 300
            candidate.file = BytesIO()
            plan = SimpleNamespace()
            def run(command, *, output_file, **kwargs):
                calls.append(command)
                folder = Path(command[command.index("-start_number")+4]).parent
                if len(calls) == 1:
                    (folder / "frame_0001.jpg").write_bytes(b"partial")
                    output_file.write(b"partial")
                    return subprocess.CompletedProcess(command, 1, b"", b"decoder unavailable")
                self.assertEqual(list(folder.glob("*.jpg")), [])
                self.assertEqual(output_file.tell(), 0)
                for i in range(1, 3):
                    (folder / f"frame_{i:04d}.jpg").write_bytes(bytes((i,)))
                output_file.write(b"YUV4MPEG2 W384 H1 F1:1 Ip A1:1 C420jpeg\n")
                output_file.write((b"FRAME\n" + bytes(768)) * 2)
                return subprocess.CompletedProcess(command, 0, b"", b"")
            window = SimpleNamespace(plan=lambda *args, **kwargs: plan)
            with patch.object(sparse, "read_window", return_value=window), \
                    patch.object(review, "compact_review_graph", return_value=None), \
                    patch("app.fragmented_review.initialization", return_value=b"header"), \
                    patch("app.fragmented_review.AdaptivePackets", return_value=SimpleNamespace(
                        input_args=["-f","mov","-i","pipe:0"], output_ticks=[])), \
                    patch.object(candidate.clip_samples, "targets", return_value=[]), \
                    patch.object(review, "run_media", side_effect=run):
                window.time_base = Fraction(1, 60000)
                decoder = SimpleNamespace(input_args=(), indexed_review=True)
                batch = candidate.batches("source.mp4", root, 2, 300, decoder, [])
                try:
                    files=next(batch)
                    self.assertEqual([f.read_bytes() for f in files],[b"\x01",b"\x02"])
                finally:
                    batch.close()
            self.assertIn("pipe:0", calls[0])
            self.assertIn("source.mp4", calls[1])
            self.assertEqual(list(root.iterdir()),[])
