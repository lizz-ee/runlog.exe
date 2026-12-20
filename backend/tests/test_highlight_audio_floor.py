from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import wave

import numpy as np
from app.alpha.audio_analyzer import AudioAnalyzer


class QuietProcessAudioTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
    def test_embedded_audio_tracks_the_displayed_video_across_offsets_and_gaps(self):
        analyzer = AudioAnalyzer()
        rate = 48000
        burst = (13000 * np.sin(2*np.pi*4020*np.arange(rate//4)/rate)).astype("<i2")
        events = [5, 17]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "video.mp4"
            ffmpeg = ["ffmpeg", "-nostdin", "-hide_banner", "-y", "-loglevel", "error",
                      "-threads", "1", "-filter_threads", "1"]
            subprocess.run([*ffmpeg, "-f", "lavfi", "-i", "color=c=blue:s=96x64:r=2:d=21",
                            "-c:v", "libx264", "-threads", "1", str(video)], check=True, timeout=15)
            for name, video_start, audio_start, gap in (
                ("aligned", 0, 0, False), ("late", 0, 2, False), ("early", 2, 0, False),
                ("edit_list", 4, 6, False), ("gap", 0, 0, True),
            ):
                with self.subTest(name=name):
                    delta = video_start - audio_start
                    pcm = np.zeros((21 + delta)*rate, dtype="<i2")
                    for second in events:
                        start = (second + delta)*rate + rate//5
                        pcm[start:start+len(burst)] = burst
                    audio = root / (name + ".wav")
                    with wave.open(str(audio), "wb") as f:
                        f.setparams((1, 2, rate, 0, "NONE", "not compressed"))
                        f.writeframes(pcm.tobytes())
                    source = root / (name + ".mp4")
                    # Preserve the packet timestamps across three missing seconds.
                    filters = ["-af", "aselect='not(between(t,8,11))'"] if gap else []
                    subprocess.run([*ffmpeg, "-itsoffset", str(video_start), "-i", str(video),
                                    "-itsoffset", str(audio_start), "-i", str(audio),
                                    "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
                                    *filters, "-c:a", "aac", "-threads", "1", str(source)],
                                   check=True, timeout=15)
                    expected = [(s, s+1, True) for s in events]
                    for sidecar in (None, str(root/"aligned.wav")):
                        result = analyzer.analyze_video(str(source), audio_path=sidecar)
                        self.assertEqual([(s.start_sec, s.end_sec, s.is_combat) for s in result], expected)

    def test_dither_is_quiet_and_higher_level_burst_remains_detectable(self):
        analyzer = AudioAnalyzer()
        rate = analyzer.sample_rate
        audio = np.zeros(rate * 60, dtype=np.float32)
        rng = np.random.default_rng(42)
        audio[5*rate:13*rate] = rng.integers(-1, 2, 8*rate) / 32768
        with patch.object(analyzer, "compute_spectral_energy", side_effect=AssertionError("unneeded FFT")):
            self.assertEqual(analyzer.detect_segments(audio), [])
        time = np.arange(8*rate) / rate
        audio[30*rate:38*rate] = 12 * np.sin(2*np.pi*4100*time) / 32768
        segments = analyzer.detect_segments(audio)
        self.assertEqual([(item.start_sec,item.end_sec,item.is_combat) for item in segments],
                         [(30,38,True)])
