"""Long scrub previews must be allowed to finish a single-threaded source scan."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.highlight_media import _D3D11Decode
from app.processing_control import ProcessingCancelled
from app.video_processor import _generate_sprite_sheet


class FullRunSpriteBudgetTests(unittest.TestCase):
    def test_fixed_jpeg_tables_only_for_low_mode_full_grids(self):
        with TemporaryDirectory() as folder:
            source = str(Path(folder) / "match.mp4")
            for resource, duration, fixed in (("low", 240, True), ("balanced", 240, False), ("low", 8, False)):
                with self.subTest(resource=resource, duration=duration), patch(
                    "app.api.settings_api.get_config_value", return_value=resource
                ), patch("app.video_processor.decode_options", return_value=None), patch(
                    "app.video_processor.write_media"
                ) as write:
                    self.assertTrue(_generate_sprite_sheet(source, duration))
                    args = write.call_args.args[0]
                    self.assertEqual("-huffman" in args, fixed)
                    if fixed:
                        self.assertEqual(args[args.index("-huffman") + 1], "default")

    def test_long_source_budget_keeps_short_clip_limits_and_tile_layout(self):
        with TemporaryDirectory() as folder:
            source = Path(folder) / "run_match.mp4"
            # Real 16:54 Outpost needed 681 s; the former 600 s cap lost its sprite.
            for duration, budget, frames in ((8, 30, 30), (240, 288, 300),
                                              (1014.983, 1217, 300), (22000, 21600, 300)):
                with self.subTest(duration=duration), patch("app.video_processor.write_media") as save:
                    self.assertTrue(_generate_sprite_sheet(str(source), duration))
                    self.assertEqual(save.call_args.kwargs["timeout"], budget)
                    self.assertEqual(save.call_args.kwargs["minimum_bytes"], 5001)
                    meta = json.loads((source.parent/"run_match_sprite.json").read_text())
                    self.assertEqual(meta, {"cols": 10, "rows": frames//10, "frames": frames})

    def test_device_failure_retries_the_original_sheet_on_cpu(self):
        mode = _D3D11Decode(download_before_sampling=True)
        with TemporaryDirectory() as folder:
            source = Path(folder)/"run.mp4"
            with patch("app.video_processor.decode_options", return_value=mode), patch(
                "app.video_processor.write_media", side_effect=[RuntimeError("device lost"), None]
            ) as save:
                self.assertTrue(_generate_sprite_sheet(str(source), 100))
            first, retry = save.call_args_list
            gpu, cpu = first.args[0], retry.args[0]
            self.assertLess(gpu.index("-hwaccel"), gpu.index("-i"))
            self.assertNotIn("-hwaccel", cpu)
            cpu_filter = "fps=3.0,scale=384:-1,tile=10x30"
            self.assertEqual(cpu[cpu.index("-vf")+1], cpu_filter)
            self.assertEqual(gpu[gpu.index("-vf")+1], "hwdownload,format=nv12,fps=3.0,format=yuv420p,scale=384:-1,tile=10x30")
            self.assertEqual(first.args[1], retry.args[1])
            self.assertEqual(first.kwargs, retry.kwargs)
            self.assertEqual(json.loads((source.parent/"run_sprite.json").read_text())["frames"], 300)

    def test_dismissal_during_device_decode_never_retries_or_publishes_metadata(self):
        mode = _D3D11Decode()
        with TemporaryDirectory() as folder:
            source = Path(folder)/"run.mp4"
            with patch("app.video_processor.decode_options", return_value=mode), patch(
                "app.video_processor.write_media", side_effect=ProcessingCancelled()
            ) as save:
                with self.assertRaises(ProcessingCancelled):
                    _generate_sprite_sheet(str(source), 100)
            self.assertEqual(save.call_count, 1)
            self.assertEqual(list(source.parent.glob("*sprite*")), [])

    def test_long_hardware_sheet_releases_decoder_before_assembly_and_cleans_up_after_failure(self):
        mode = _D3D11Decode()
        for failure in (None, RuntimeError("assembly failed"), ProcessingCancelled()):
            with self.subTest(failure=failure), TemporaryDirectory() as folder:
                source = Path(folder) / "run.mp4"
                calls = []
                def write(cmd, path, **kwargs):
                    calls.append((cmd, path, kwargs["timeout"]))
                    if len(calls) == 1:
                        self.assertIn("-hwaccel", cmd)
                        self.assertEqual(path.name, "samples.y4m")
                        self.assertEqual(cmd[cmd.index("-frames:v")+1], "300")
                        path.write_bytes(b"private scaled thumbnails")
                    elif len(calls) == 2:
                        self.assertNotIn("-hwaccel", cmd)
                        self.assertEqual(Path(cmd[cmd.index("-i")+1]).read_bytes(), b"private scaled thumbnails")
                        self.assertEqual(cmd[cmd.index("-vf")+1], "tile=10x30")
                        if failure:
                            raise failure
                    else:
                        self.assertFalse(calls[0][1].exists())
                        self.assertNotIn("-hwaccel", cmd)
                        self.assertEqual(cmd[cmd.index("-i")+1], str(source))
                with patch("app.video_processor.decode_options", return_value=mode), patch(
                    "app.video_processor.sampling_info", return_value={"streams":[{"width":2560,"height":1440}]}
                ), patch("app.video_processor.shutil.disk_usage", return_value=SimpleNamespace(free=100*1024**2)), patch(
                    "app.video_processor.write_media", side_effect=write
                ):
                    if isinstance(failure, ProcessingCancelled):
                        with self.assertRaises(ProcessingCancelled):
                            _generate_sprite_sheet(str(source), 240)
                    else:
                        self.assertTrue(_generate_sprite_sheet(str(source), 240))
                self.assertEqual(len(calls), 3 if isinstance(failure, RuntimeError) else 2)
                self.assertEqual([c[2] for c in calls[:2]], [288,30])
                self.assertFalse(calls[0][1].parent.exists())
                self.assertEqual((Path(folder)/"run_sprite.json").exists(), not isinstance(failure, ProcessingCancelled))

    def test_large_sheet_keeps_single_pass_for_small_disk_or_unbounded_geometry(self):
        mode = _D3D11Decode()
        for width, height, free in ((2560,1440,1), (1440,2560,200), (0,0,200)):
            with self.subTest(size=(width,height), free=free), TemporaryDirectory() as folder, patch(
                "app.video_processor.decode_options", return_value=mode
            ), patch("app.video_processor.sampling_info", return_value={"streams":[{"width":width,"height":height}]}), patch(
                "app.video_processor.shutil.disk_usage", return_value=SimpleNamespace(free=free*1024**2)
            ), patch("app.video_processor.write_media") as write:
                self.assertTrue(_generate_sprite_sheet(str(Path(folder)/"run.mp4"), 240))
                self.assertEqual(write.call_count,1)
                self.assertIn("tile=10x30", write.call_args.args[0][write.call_args.args[0].index("-vf")+1])
