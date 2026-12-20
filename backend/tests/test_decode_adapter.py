"""Windows multi-adapter selection and repeatable device-loss recovery."""
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from app import decode_adapter as adapter, highlight_media as media, video_processor
from app.alpha import hud_detector as hud
from app.processing_control import processing_work


class DecodeAdapterTests(unittest.TestCase):
    def test_integrated_decode_fallback_keeps_identity_as_ordinals_change(self):
        selected = adapter.IntegratedAdapter((3, 55), 0x1002)
        settings = {"resource_mode":"low", "low_decode_adapter":"integrated", "hardware_acceleration":True}
        video = {"codec_name":"hevc", "pix_fmt":"yuv420p"}
        with patch.object(media.os, "name", "nt"), processing_work(lambda: None, lambda: False), \
                patch.object(media, "sampling_info", return_value={"streams":[video]}), \
                patch("app.api.settings_api.get_config_value", side_effect=settings.get), \
                patch.object(adapter, "integrated_decode_adapter", return_value=selected) as find:
            first, cpu = media.decode_modes(media.decode_options("run.mp4"))
            self.assertIsNone(cpu)
            self.assertTrue(first.indexed_review)
            with patch.object(adapter.IntegratedAdapter, "current_index", side_effect=[1, 0, OSError("removed")]):
                args = media._bind_device(first.input_args)
                self.assertEqual(args[args.index("-hwaccel")+1], "d3d11va")
                self.assertEqual(args[args.index("-hwaccel_device")+1], "1")
                args = media._bind_device(first.input_args)
                self.assertEqual(args[args.index("-hwaccel")+1], "d3d11va")
                self.assertEqual(args[args.index("-hwaccel_device")+1], "0")
                with self.assertRaises(OSError):
                    media._bind_device(first.input_args)
            video["codec_name"] = "h264"
            self.assertFalse(media.decode_options("run.mp4").indexed_review)
            find.return_value = None
            self.assertIsNone(media.decode_options("run.mp4"))
            settings["hardware_acceleration"] = False
            find.reset_mock()
            self.assertIsNone(media.decode_options("run.mp4"))
            find.assert_not_called()

    def test_integrated_selection_uses_reported_property_and_honors_os_preference(self):
        discrete = SimpleNamespace(luid_high=0, luid_low=21, vendor=0x1002)
        integrated = SimpleNamespace(luid_high=0, luid_low=55, vendor=0x1002)
        with patch.object(adapter.sys, "platform", "win32"), patch.object(adapter.shutil, "which", return_value="ffmpeg.exe"), \
                patch.object(adapter, "_user_preferences", return_value=[("gpupreference","1")]) as prefs, \
                patch.object(adapter, "_factory", return_value=MagicMock()), \
                patch.object(adapter, "_ordinary_adapters", return_value=[discrete, None, integrated]) as inventory, \
                patch.object(adapter, "_is_integrated", side_effect=lambda luid: luid == (0, 55)):
            device = adapter.integrated_decode_adapter()
            self.assertEqual(device, adapter.IntegratedAdapter((0, 55), 0x1002))
            self.assertEqual(device.current_index(), 2)
            inventory.return_value = [integrated, discrete]
            self.assertEqual(device.current_index(), 0)
            inventory.return_value = [discrete]
            with self.assertRaises(OSError):
                device.current_index()
            self.assertIsNone(adapter.integrated_decode_adapter())
            for preference in (("gpupreference","2"), ("specificadapter","21")):
                with self.subTest(preference=preference):
                    inventory.reset_mock()
                    prefs.return_value = [preference]
                    self.assertIsNone(adapter.integrated_decode_adapter())
                    inventory.assert_not_called()

    def test_integrated_setting_default_validation_and_persistence(self):
        from fastapi import HTTPException
        from app.api import settings_api
        saved = {}
        with patch.object(settings_api, "_load_settings", side_effect=lambda: saved.copy()), \
                patch.object(settings_api, "_save_settings", side_effect=saved.update), \
                patch.object(settings_api.ai_client, "find_cli", return_value=None):
            self.assertEqual(settings_api.get_settings()["low_decode_adapter"], "windows")
            with self.assertRaises(HTTPException):
                settings_api.update_config(settings_api.ConfigUpdate(key="low_decode_adapter", value="unknown"))
            settings_api.update_config(settings_api.ConfigUpdate(key="low_decode_adapter", value="integrated"))
            self.assertEqual(settings_api.get_settings()["low_decode_adapter"], "integrated")

    def test_secondary_gpu_releases_surfaces_early_and_device_loss_restores_default_order(self):
        early = "hwdownload,format=nv12,fps=1,format=yuv420p"
        late = "fps=1,hwdownload,format=nv12,format=yuv420p"
        preferred, default, cpu = media.decode_modes(media._D3D11Decode(adapter_index=1))
        self.assertEqual(preferred.sample_filter("fps=1"), early)
        self.assertEqual(default.sample_filter("fps=1"), late)
        self.assertIsNone(cpu)
        self.assertEqual(media._D3D11Decode(adapter_index=0).sample_filter("fps=1"), late)
        self.assertEqual(media._D3D11Decode(download_before_sampling=True).sample_filter("fps=1"), early)

    def test_multiple_hardware_adapters_use_the_original_ordinal(self):
        first, second = (0, 17), (0, 33)
        self.assertEqual(adapter._index_for_luid(second, [first, None, second]), 2)
        self.assertEqual(adapter._index_for_luid(first, [first, second]), 0)
        for preferred, inventory in ((first, [None, first]), (None, [first, second]), (first, []),
                                     (second, [first, (1, 33)])):
            self.assertIsNone(adapter._index_for_luid(preferred, inventory))

    def test_explicit_windows_preferences_and_unavailable_dxgi_leave_default_device(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            ffmpeg = root / "resources" / "media-tools" / "ffmpeg.exe"
            for target in (ffmpeg, root / "runlog.exe", Path(sys.executable)):
                def value(_key, name):
                    if Path(name) == target:
                        return "SwapEffectUpgradeEnable=1;GpuPreference=1;", 1
                    raise FileNotFoundError()
                registry = SimpleNamespace(OpenKey=MagicMock(), QueryValueEx=value, HKEY_CURRENT_USER=1)
                with self.subTest(target=target), patch.dict(sys.modules, {"winreg":registry}), \
                     patch.object(adapter.sys, "platform", "win32"), \
                     patch.object(adapter.shutil, "which", return_value=str(ffmpeg)), patch.object(adapter, "_query_adapter_index") as probe:
                    self.assertIsNone(adapter.preferred_decode_adapter())
                    probe.assert_not_called()
            with patch.object(adapter.sys, "platform", "win32"), \
                 patch.object(adapter.shutil, "which", return_value=str(ffmpeg)), \
                 patch.object(adapter, "_has_user_preference", return_value=False), \
                 patch.object(adapter, "_query_adapter_index", side_effect=OSError("No factory")):
                self.assertIsNone(adapter.preferred_decode_adapter())

    def test_only_balanced_guarded_hardware_queries_dxgi(self):
        info = {"streams": [{"codec_name":"hevc","pix_fmt":"yuv420p","field_order":"progressive"}]}
        settings = {"hardware_acceleration":True,"resource_mode":"low"}
        with patch.object(media.os, "name", "nt"), patch.object(media, "sampling_info", return_value=info), \
             patch("app.api.settings_api.get_config_value", side_effect=settings.get), \
             patch.object(adapter, "preferred_decode_adapter", return_value=1) as probe:
            self.assertIsNone(media.decode_options("capture.mp4"))
            with processing_work(lambda:None, lambda:False):
                self.assertNotIn("-hwaccel_device", media.decode_options("capture.mp4").input_args)
                settings.update(hardware_acceleration=False, resource_mode="balanced")
                self.assertIsNone(media.decode_options("capture.mp4"))
                probe.assert_not_called()
                settings["hardware_acceleration"] = True
                self.assertEqual(media.decode_options("capture.mp4").input_args[-2:], ("-hwaccel_device","1"))
                probe.assert_called_once_with()

    def test_hud_retries_only_current_interval_and_keeps_working_device(self):
        for default_works in (True, False):
            attempts = []
            def decode(cmd, **_kw):
                folder = Path(cmd[-1]).parent
                start = int(cmd[cmd.index("-start_number")+1])
                device = "selected" if "-hwaccel_device" in cmd else "default" if "-hwaccel" in cmd else "cpu"
                attempts.append((start,device))
                self.assertFalse((folder/"frame_9999.jpg").exists())
                if start==3 and (device=="selected" or (device=="default" and not default_works)):
                    (folder/"frame_9999.jpg").write_bytes(b"partial")
                    return subprocess.CompletedProcess(cmd, 1, b"", b"device lost")
                for n in range(start,min(start+2,6)):
                    (folder/f"frame_{n:04d}.jpg").write_bytes(bytes([n]))
                return subprocess.CompletedProcess(cmd,0,b"",b"")
            with self.subTest(default_works=default_works), TemporaryDirectory() as root, \
                 patch.object(hud,"_can_batch_frames",return_value=True), patch.object(hud,"_BATCH_SECONDS",2), \
                 patch.object(hud,"_expected_sample_count",return_value=5), \
                 patch.object(hud,"decode_options",return_value=media._D3D11Decode(adapter_index=1)), \
                 patch.object(hud,"run_media",side_effect=decode):
                detector = hud.HUDDetector.__new__(hud.HUDDetector)
                read = [f.read_bytes()[0] for _,files in detector._frame_batches("video.mp4",1,root) for f in files]
                self.assertEqual(read,list(range(1,6)))
                expected = [(1,"selected"),(3,"selected"),(3,"default")]
                expected += [(5,"default")] if default_works else [(3,"cpu"),(5,"cpu")]
                self.assertEqual(attempts,expected)
                self.assertFalse(list(Path(root).iterdir()))

    def test_preview_retries_unpinned_hardware_then_software(self):
        with TemporaryDirectory() as folder, \
             patch.object(video_processor,"decode_options",return_value=media._D3D11Decode(adapter_index=1)), \
             patch.object(video_processor,"write_media",side_effect=[RuntimeError("lost"),RuntimeError("unavailable"),None]) as write:
            self.assertTrue(video_processor._generate_sprite_sheet(str(Path(folder)/"clip.mp4"), 8))
        calls=[call.args[0] for call in write.call_args_list]
        self.assertEqual([("-hwaccel_device" in cmd,"-hwaccel" in cmd) for cmd in calls],
                         [(True,True),(False,True),(False,False)])
