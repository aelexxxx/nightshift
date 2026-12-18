"""F6: Technische Analyse an echtem synthetischem Material und reine DSP-Einheiten."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from nightshift import video_analyse


class VideoAnalyseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            raise unittest.SkipTest("ffmpeg/ffprobe nicht vorhanden; echte Medienprüfung entfällt")
        cls._tmp = tempfile.TemporaryDirectory(prefix="nightshift-analyse-")
        cls.root = Path(cls._tmp.name)
        cls.video = cls.root / "testsrc.mp4"
        args = [shutil.which("ffmpeg"), "-y", "-v", "error",
                "-f", "lavfi", "-i", "testsrc=size=360x640:rate=15:duration=3",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=3",
                "-map", "0:v:0", "-map", "1:a:0", "-shortest", "-c:v", "libx264", "-preset", "veryfast",
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart", str(cls.video)]
        subprocess.run(args, check=True, capture_output=True, timeout=60)

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "_tmp"):
            cls._tmp.cleanup()

    def test_proxy_folgt_keinem_symlink(self):
        link = self.root / "proxy-link.mp4"
        link.symlink_to(self.video)
        with self.assertRaisesRegex(video_analyse.AnalyseFehler, "Symlink"):
            video_analyse.extrahiere_proxy(self.video, link)

    def test_echte_analyse_liefert_metadaten_szenen_lautheit_und_proxy(self):
        proxy = self.root / "proxy.mp4"
        out = video_analyse.analysiere_video(self.video, mit_proxy=True, proxy_pfad=proxy)
        self.assertEqual(out["format"], {"breite": 360, "hoehe": 640, "fps": 15.0, "dauer_s": 3.0})
        self.assertEqual(out["codecs"], {"video": "h264", "audio": "aac"})
        self.assertEqual(out["szenen_erkennung"], "pyscenedetect")
        self.assertTrue(out["szenen"])
        self.assertEqual(out["szenen"][0]["von_s"], 0.0)
        self.assertAlmostEqual(out["szenen"][-1]["bis_s"], 3.0, places=2)
        self.assertTrue(all(s["bis_s"] > s["von_s"] for s in out["szenen"]))
        self.assertIsNotNone(out["lautheit_lufs"])
        self.assertLess(out["lautheit_lufs"], 0)
        self.assertIsInstance(out["onsets"], list)
        self.assertGreaterEqual(out["bpm"], 0)
        self.assertTrue(proxy.is_file())
        self.assertEqual(out["proxy_bytes"], proxy.stat().st_size)
        self.assertLessEqual(out["proxy_bytes"], video_analyse.MAX_PROXY_BYTES)
        meta = video_analyse.ffprobe_metadaten(proxy)
        self.assertLessEqual(meta["format"]["hoehe"], 480)
        self.assertEqual(meta["format"]["fps"], 15.0)

    def test_fehlendes_opencv_nutzt_echten_ffmpeg_scdet_rueckfall(self):
        with mock.patch.object(video_analyse, "_szenen_pyscenedetect", side_effect=ModuleNotFoundError("cv2")):
            out = video_analyse.analysiere_video(self.video)
        self.assertEqual(out["szenen_erkennung"], "ffmpeg-scdet")
        self.assertEqual(out["szenen"][0]["von_s"], 0.0)
        self.assertAlmostEqual(out["szenen"][-1]["bis_s"], 3.0, places=2)

    def test_onsets_und_bpm_bei_synthetischem_120_bpm_klick(self):
        rate = 11025
        samples = np.zeros(rate * 4, dtype=np.float32)
        for beat in range(8):
            start = int(beat * 0.5 * rate)
            t = np.arange(300) / rate
            samples[start:start + 300] = (0.8 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
        onsets, bpm = video_analyse._onsets_und_bpm(samples, rate)
        self.assertGreaterEqual(len(onsets), 6)
        self.assertAlmostEqual(bpm, 120, delta=3)

    def test_szenen_grenzen_werden_sortiert_und_begrenzt(self):
        scenes = video_analyse._szenen_aus_schnitten([2.0, 0.0, 1.0, 3.0], 3.0)
        self.assertEqual(scenes, [(0.0, 1.0), (1.0, 2.0), (2.0, 3.0)])

    def test_fehlende_datei_ist_klarer_fehler(self):
        with self.assertRaisesRegex(video_analyse.AnalyseFehler, "Keine reguläre"):
            video_analyse.ffprobe_metadaten(self.root / "fehlt.mp4")


if __name__ == "__main__":
    unittest.main()
