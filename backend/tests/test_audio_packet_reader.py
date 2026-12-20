"""Exercise process-loopback packet leases, empty wakes, sample positions and flags."""
import ctypes
import io
import os
import struct
import threading
import unittest
import wave
from unittest.mock import Mock, patch

from app import wasapi_loopback as wasapi


@unittest.skipUnless(os.name == "nt", "Windows process-loopback packet ABI")
class PacketReaderTests(unittest.TestCase):
    def render_packets(self, rows):
        # A real process-loopback endpoint can report device position zero
        # for all packets. qpc_shift is in 100 ns ticks relative to 10 ms blocks.
        stream = io.BytesIO()
        events = []
        with wave.open(stream, "wb") as wav:
            wav.setparams((2, 2, 48000, 0, "NONE", ""))
            writer = wasapi._PacketTimeline(wav, 48000, 2, lambda *args: events.append(args))
            for i, (qpc_shift, flags, position, missing) in enumerate(rows):
                pcm = struct.pack("<hh", i+1, -(i+1)) * 480
                clock = 0 if flags & 4 else 1_000_000_000 + i * 100_000 + qpc_shift
                writer.append(pcm, 480, flags, clock, position, missing)
            writer.flush_pending()
        with wave.open(io.BytesIO(stream.getvalue())) as wav:
            return wav.readframes(wav.getnframes()), events

    def test_zero_position_qpc_gap_keeps_both_channels_at_the_correct_sample(self):
        rows = [(0, 0, 0, 0), (0, 0, 0, 0), (130_000, 0, 0, 0), (130_000, 0, 0, 0)]
        samples, events = self.render_packets(rows)
        channels = [struct.pack("<hh", n, -n) * 480 for n in (1, 2, 3, 4)]
        self.assertEqual(samples, channels[0] + channels[1] + bytes(624*4) + channels[2] + channels[3])
        self.assertEqual([n for n, _, _ in events], [480, 480, 1104, 480])
        self.assertAlmostEqual(events[2][1], 100.02)

    def test_isolated_clock_errors_do_not_insert_or_remove_samples(self):
        sequences = [
            [0, 180_000, 0, 0], [0, -180_000, 0, 0],
            [0, 2_000_000_000, 0, 0], [0, -180_000, -180_000, -180_000],
            [0, 2_000, -2_000, 0], [0, 0, 0, 210_000],
        ]
        expected = b"".join(struct.pack("<hh", n, -n)*480 for n in range(1, 5))
        for times in sequences:
            with self.subTest(times=times):
                data, events = self.render_packets([(shift, 0, 0, 0) for shift in times])
                self.assertEqual(data, expected)
                self.assertEqual(len(events), 4)
        data, _ = self.render_packets([(0, 0, 0, 0), (180_000, 4, 0, 0), (180_000, 0, 0, 0), (180_000, 0, 0, 0)])
        self.assertEqual(data, expected)

    def test_successive_forward_gaps_are_inserted_before_their_own_packets(self):
        rows = [(0, 0, 0, 0), (200_000, 0, 0, 0), (280_000, 0, 0, 0), (280_000, 0, 0, 0)]
        data, events = self.render_packets(rows)
        blocks = [struct.pack("<hh", n, -n) * 480 for n in (1, 2, 3, 4)]
        self.assertEqual(data, blocks[0] + bytes(960*4) + blocks[1] + bytes(384*4) + blocks[2] + blocks[3])
        self.assertEqual([n for n, _, _ in events], [480, 1440, 864, 480])

    def test_valid_device_gap_takes_precedence_over_qpc(self):
        data, events = self.render_packets([(0, 0, 0, 0), (150_000, 0, 1200, 720), (150_000, 0, 1680, 0)])
        self.assertEqual(len(data)//4, 480*3 + 720)
        self.assertEqual([n for n, _, _ in events], [480, 1200, 480])

    def test_empty_wakes_do_not_reuse_packet_and_pcm_stays_sample_exact(self):
        stop = threading.Event()
        first = struct.pack("<4h", -32768, 32767, -999, 3)
        second = struct.pack("<2h", 123, -456)
        third = struct.pack("<4h", -10, 10, 50, -50)
        packets = iter([
            None, (first, 2, 4, 0, 0), (second, 1, 0, 200, 1_000_000_000),
            None, (third, 2, 0, 204, 1_000_010_000), (None, 2, 2, 206, 1_000_020_000),
        ])
        backing = []
        releases, callbacks = [], []
        def read(_client, address, count, flags, position, qpc):
            try:
                item = next(packets)
            except StopIteration:
                stop.set()
                return wasapi._AUDCLNT_S_BUFFER_EMPTY
            if item is None:
                return wasapi._AUDCLNT_S_BUFFER_EMPTY
            pcm, n, flag, pos, clock = item
            if pcm:
                backing.append(ctypes.create_string_buffer(pcm))
                address._obj.value = ctypes.addressof(backing[-1])
            else:
                address._obj.value = None
            count._obj.value, flags._obj.value = n, flag
            position._obj.value, qpc._obj.value = pos, clock
            return 0
        def release(_client, n):
            releases.append(n)
            return 0
        stream = io.BytesIO()
        with wave.open(stream, "wb") as wav, patch.object(wasapi, "_bind_method",
                side_effect=[read, release]) as bindings:
            wav.setparams((2, 2, 48000, 0, 'NONE', ''))
            wait = Mock()
            wasapi._drain_audio(None, wav, stop, wait, 48000, 2, lambda *r: callbacks.append(r))
            self.assertEqual(bindings.call_count, 2)
            self.assertEqual(wait.call_count, 3)
        with wave.open(io.BytesIO(stream.getvalue())) as wav:
            self.assertEqual(wav.getnframes(), 10)
            self.assertEqual(wav.readframes(10), first + second + bytes(3 * 4) + third + bytes(2 * 4))
        self.assertEqual(releases, [2, 1, 2, 2])
        self.assertEqual(callbacks[:2], [(2, None, 4), (1, 100.0, 0)])
        self.assertEqual(callbacks[2:], [(5, 100.001 - 3 / 48000, 1), (2, 100.002, 2)])

    def test_failed_write_releases_leased_packet(self):
        def get(_client, _address, count, flags, _position, _qpc):
            count._obj.value = 480
            flags._obj.value = 2
            return 0
        wav = Mock()
        wav.writeframesraw.side_effect = OSError("disk full")
        release = Mock(return_value=0)
        with patch.object(wasapi, "_bind_method", side_effect=[get, release]), self.assertRaisesRegex(OSError, "disk full"):
            wasapi._drain_audio(None, wav, threading.Event(), Mock(), 48000, 2, None)
        release.assert_called_once_with(None, 480)

    def test_failed_event_setup_retries_same_pid_and_format_before_writing(self):
        stop = threading.Event()
        with patch.object(wasapi, "_record_process", side_effect=[wasapi._EventSetupUnavailable(), None]) as capture:
            wasapi.record_process_loopback(427, "audio.wav", stop, 48000, 2)
        args = (427, "audio.wav", stop, 48000, 2, None)
        self.assertEqual([call.args for call in capture.call_args_list], [args, args])
        self.assertEqual([call.kwargs["event_driven"] for call in capture.call_args_list], [True, False])

    def test_capture_error_after_start_does_not_reopen_or_overwrite_wav(self):
        with patch.object(wasapi, "_record_process", side_effect=OSError("removed")) as capture:
            with self.assertRaisesRegex(OSError, "removed"):
                wasapi.record_process_loopback(427, "audio.wav", threading.Event())
        capture.assert_called_once()
