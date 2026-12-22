"""F6: Schema, ASS, Filtergraph, Ressourcenschutz und echter synthetischer Render."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from nightshift import video_render


def gueltiger_plan() -> dict:
    return {
        "schema": "schnittplan/v1", "vorlage_id": 7,
        "ausgabe": {"breite": 1080, "hoehe": 1920, "fps": 30},
        "audio": {"sprache_datei": "material/sprache.wav", "musik_datei": "material/musik.wav",
                  "musik_ducking_db": -16, "synthetische_stimme": False},
        "untertitel": {"aktiv": True, "stil": "wort_hervorhebung", "transkribieren": False,
                       "woerter": [{"start": 0.0, "end": 0.4, "word": "Drei"},
                                   {"start": 0.4, "end": 0.8, "word": "Ideen"},
                                   {"start": 0.8, "end": 1.2, "word": "bleiben"},
                                   {"start": 1.2, "end": 1.6, "word": "sichtbar."}]},
        "clips": [
            {"slot_nr": 1, "quelle_datei": "material/hook.mp4", "trim_von_s": 0.0, "trim_bis_s": 1.0,
             "dauer_s": 1.0, "text_overlay": "Welche Idee bleibt? 50% {klar} [sichtbar]", "uebergang": "cut"},
            {"slot_nr": 2, "quelle_datei": "material/kern.mp4", "trim_von_s": 1.0, "trim_bis_s": 2.0,
             "dauer_s": 1.0, "text_overlay": "Ordnung entsteht im Alltag", "uebergang": "fade"},
            {"slot_nr": 3, "quelle_datei": "material/cta.mp4", "trim_von_s": 2.0, "trim_bis_s": 3.0,
             "dauer_s": 1.0, "text_overlay": "Mehr im Profil", "uebergang": "cut"},
        ],
    }


class RenderUnitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="nightshift-render-unit-")
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_gueltiger_plan_und_dokumentierte_werte(self):
        out = video_render.schnittplan_pruefen(gueltiger_plan())
        self.assertEqual(out["ausgabe"], {"breite": 1080, "hoehe": 1920, "fps": 30})
        self.assertEqual([c["slot_nr"] for c in out["clips"]], [1, 2, 3])
        self.assertEqual(out["untertitel"]["woerter"][3]["word"], "sichtbar.")

    def test_pfadausbruch_und_unbekannte_werte_werden_abgelehnt(self):
        for bad in ("../fremd.mp4", "material/../../fremd.mp4", "/tmp/fremd.mp4",
                    "material\\..\\fremd.mp4", "C:\\fremd.mp4"):
            with self.subTest(bad=bad):
                plan = gueltiger_plan()
                plan["clips"][0]["quelle_datei"] = bad
                with self.assertRaises(video_render.SchemaFehler) as caught:
                    video_render.schnittplan_pruefen(plan)
                self.assertIn("plan.clips[0].quelle_datei", {f["pfad"] for f in caught.exception.fehler})
        plan = gueltiger_plan()
        plan["clips"][1]["uebergang"] = "magie"
        with self.assertRaisesRegex(video_render.SchemaFehler, "Unbekannter Wert"):
            video_render.schnittplan_pruefen(plan)

    def test_symlink_aus_dem_arbeitsordner_wird_abgelehnt(self):
        plan = video_render.schnittplan_pruefen(gueltiger_plan())
        (self.root / "material").mkdir()
        outside = self.root.parent / "ausserhalb.mp4"
        outside.write_bytes(b"fremd")
        link = self.root / "material" / "hook.mp4"
        link.symlink_to(outside)
        with self.assertRaisesRegex(video_render.SchemaFehler, "außerhalb"):
            video_render.quelldateien_pruefen(plan, self.root)
        outside.unlink()

    def test_ausgaben_folgen_keinen_symlinks(self):
        plan = self.root / "plan.json"
        plan.write_text(json.dumps(gueltiger_plan()))
        material = self.root / "material"
        material.mkdir()
        for name in ("hook.mp4", "kern.mp4", "cta.mp4", "sprache.wav", "musik.wav"):
            (material / name).touch()
        with tempfile.TemporaryDirectory() as ausserhalb:
            fremd = Path(ausserhalb) / "privat"
            fremd.write_bytes(b"privat")
            for suffix in (".mp4", ".jpg", ".ass"):
                link = plan.with_suffix(suffix)
                link.symlink_to(fremd)
                with self.assertRaisesRegex(video_render.SchemaFehler, "Symlink"):
                    video_render.rendere_schnittplan(plan)
                self.assertEqual(fremd.read_bytes(), b"privat")
                link.unlink()

    def test_ass_hat_safe_zone_zeilenumbruch_und_wort_hervorhebung(self):
        plan = video_render.schnittplan_pruefen(gueltiger_plan())
        path = self.root / "untertitel.ass"
        video_render.erstelle_ass(plan["untertitel"]["woerter"], path)
        raw = path.read_text(encoding="utf-8")
        self.assertIn("PlayResX: 1080", raw)
        self.assertIn("PlayResY: 1920", raw)
        self.assertIn(r"\pos(540,1421)", raw)
        plain = re.sub(r"\{[^}]*\}", "", raw)
        self.assertIn("DreiIdeen,bleibensichtbar.", plain.replace(r"\N", ",").replace(" ", ""))
        self.assertIn(r"\c&H0000FFFF&", raw)
        self.assertIn("Dialogue: 0,0:00:00.00,0:00:00.40", raw)
        geladen = __import__("pysubs2").load(str(path))
        self.assertEqual(len(geladen.events), 4)

    def test_filtergraph_enthaelt_trim_xfade_overlay_ass_ducking_und_loudnorm(self):
        plan = video_render.schnittplan_pruefen(gueltiger_plan())
        names = [c["quelle_datei"] for c in plan["clips"]] + ["material/sprache.wav", "material/musik.wav"]
        quellen = {name: self.root / name for name in names}
        graph = video_render.baue_filtergraph(plan, quellen, {0: self.root / "text.txt"},
                                              ass_pfad=self.root / "u.ass", schriftdatei=self.root / "font.ttf")
        for expected in ("trim=start=0.000000:end=1.000000", "scale=1080:1920", "setsar=1", "fps=30",
                         "drawtext=", "expansion=none", "concat=n=2:v=1:a=0", "xfade=transition=fade",
                         "offset=1.000000", "ass=filename=", "sidechaincompress=", "loudnorm=I=-14",
                         "aresample=48000"):
            self.assertIn(expected, graph)

    def test_render_lock_ist_exklusiv(self):
        with video_render._render_lock(self.root):
            with self.assertRaisesRegex(video_render.RenderFehler, "bereits"):
                with video_render._render_lock(self.root):
                    pass

    def test_videotoolbox_ungueltige_bildrate_trotz_exit_null(self):
        ziel = self.root / "render.mp4"
        args = ["ffmpeg", "-c:v", "h264_videotoolbox", "-c:a", "aac", str(ziel)]
        for zweites in (None, video_render.RenderFehler("Ersatz fehlerhaft")):
            with (self.subTest(ersatz=zweites), mock.patch.object(video_render, "_prozess") as lauf,
                  mock.patch.object(video_render, "_pruefe_ausgabe",
                                    side_effect=[video_render.RenderFehler("Bildrate"), zweites]) as pruefung):
                daten = (args, ziel, "h264_videotoolbox", time.monotonic() + 30, gueltiger_plan(), 3.0)
                if zweites:
                    with self.assertRaisesRegex(video_render.RenderFehler, "Ersatz fehlerhaft"):
                        video_render._render_mit_fallback(*daten)
                else:
                    self.assertEqual(video_render._render_mit_fallback(*daten)[0], "libx264")
                self.assertEqual(lauf.call_count, 2)
                self.assertIn("libx264", lauf.call_args.args[0])
                self.assertEqual(pruefung.call_count, 2)

    def test_abgelaufenes_renderbudget_startet_keinen_prozess(self):
        with mock.patch.object(video_render, "_prozess") as lauf:
            with self.assertRaisesRegex(video_render.RenderFehler, "Zeitlimit"):
                video_render._render_mit_fallback([], self.root / "render.mp4", "h264_videotoolbox",
                                                  time.monotonic() - 1, gueltiger_plan(), 3.0)
            lauf.assert_not_called()

    def test_videotoolbox_fehler_faellt_auf_libx264_zurueck(self):
        ziel = self.root / "clip.mp4"
        args = ["ffmpeg", "-c:v", "h264_videotoolbox", "-b:v", "5M", "-pix_fmt", "yuv420p",
                "-c:a", "aac", str(ziel)]
        with (mock.patch.object(video_render, "_prozess", side_effect=[video_render.RenderFehler("GPU"), {"ok": 1}]) as run,
              mock.patch.object(video_render, "_pruefe_ausgabe")):
            encoder, result = video_render._render_mit_fallback(
                args, ziel, "h264_videotoolbox", time.monotonic() + 30, gueltiger_plan(), 3.0)
        self.assertEqual(encoder, "libx264")
        self.assertEqual(result, {"ok": 1})
        fallback = run.call_args_list[1].args[0]
        self.assertIn("libx264", fallback)
        self.assertNotIn("h264_videotoolbox", fallback)
        self.assertNotIn("-b:v", fallback)
        self.assertEqual(fallback.count("-pix_fmt"), 1)

    def test_maximale_dauer_und_ausgabebegrenzung_sind_verbindlich(self):
        plan = gueltiger_plan()
        plan["clips"] = [dict(plan["clips"][0], slot_nr=i + 1, trim_bis_s=90.0, dauer_s=90.0) for i in range(3)]
        with self.assertRaisesRegex(video_render.SchemaFehler, "Gesamtdauer"):
            video_render.schnittplan_pruefen(plan)
        self.assertEqual(video_render.MAX_AUSGABE_BYTES, 150 * 1024 * 1024)
        self.assertEqual(video_render.RENDER_TIMEOUT_S, 600)
    def test_timeout_und_dateigroesse_werden_hart_durchgesetzt(self):
        with self.assertRaisesRegex(video_render.RenderFehler, "Zeitlimit"):
            video_render._prozess([sys.executable, "-c", "import time; time.sleep(5)"], 0.05)
        path = self.root / "zu-gross.mp4"
        path.write_bytes(b"123")
        plan = video_render.schnittplan_pruefen(gueltiger_plan())
        with mock.patch.object(video_render, "MAX_AUSGABE_BYTES", 2):
            with self.assertRaisesRegex(video_render.RenderFehler, "150 MB"):
                video_render._pruefe_ausgabe(path, plan, 3.0)
        self.assertFalse(path.exists())


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe nicht vorhanden")
class EchterRenderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="nightshift-echter-render-")
        cls.root = Path(cls.tmp.name)
        material = cls.root / "material"
        material.mkdir()
        for name in ("hook", "kern", "cta"):
            args = [shutil.which("ffmpeg"), "-y", "-v", "error",
                    "-f", "lavfi", "-i", "testsrc=size=360x640:rate=15:duration=3",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=3",
                    "-map", "0:v:0", "-map", "1:a:0", "-shortest", "-c:v", "libx264", "-preset", "veryfast",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", str(material / f"{name}.mp4")]
            subprocess.run(args, check=True, capture_output=True, timeout=60)
        for name, frequency in (("sprache", 440), ("musik", 220)):
            subprocess.run([shutil.which("ffmpeg"), "-y", "-v", "error", "-f", "lavfi", "-i",
                            f"sine=frequency={frequency}:sample_rate=48000:duration=3", "-c:a", "pcm_s16le",
                            str(material / f"{name}.wav")], check=True, capture_output=True, timeout=60)
        cls.plan_pfad = cls.root / "schnittplan.json"
        cls.plan_pfad.write_text(json.dumps(gueltiger_plan()), encoding="utf-8")
        cls.result = video_render.rendere_schnittplan(cls.plan_pfad, arbeitsordner=cls.root, timeout_s=180)
        print(f"F6 Render: {cls.result['render_s']:.3f}s, Prozess {cls.result['prozess_s']:.3f}s, "
              f"RAM-Hochwert {cls.result['max_rss_kb'] / 1024:.1f} MiB, Encoder {cls.result['encoder']}, "
              f"MP4 {cls.result['bytes']} Bytes")
        ohne_musik = gueltiger_plan()
        ohne_musik["clips"] = ohne_musik["clips"][:1]
        ohne_musik["audio"].pop("musik_datei")
        ohne_musik["untertitel"]["woerter"] = ohne_musik["untertitel"]["woerter"][:2]
        cls.ohne_musik_plan = cls.root / "ohne-musik.json"
        cls.ohne_musik_plan.write_text(json.dumps(ohne_musik), encoding="utf-8")
        cls.ohne_musik_result = video_render.rendere_schnittplan(
            cls.ohne_musik_plan, arbeitsordner=cls.root, timeout_s=180)

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "tmp"):
            cls.tmp.cleanup()

    def test_mp4_ist_instagram_konform_und_abspielbar(self):
        result = self.result
        video = Path(result["video"])
        self.assertTrue(video.is_file())
        proc = subprocess.run([shutil.which("ffprobe"), "-v", "error", "-show_streams", "-show_format", "-of", "json",
                               str(video)], check=True, capture_output=True, timeout=30)
        raw = json.loads(proc.stdout)
        v = next(s for s in raw["streams"] if s["codec_type"] == "video")
        a = next(s for s in raw["streams"] if s["codec_type"] == "audio")
        self.assertEqual((v["width"], v["height"], v["avg_frame_rate"]), (1080, 1920, "30/1"))
        self.assertEqual((v["codec_name"], v["pix_fmt"]), ("h264", "yuv420p"))
        self.assertEqual((a["codec_name"], a["sample_rate"]), ("aac", "48000"))
        self.assertAlmostEqual(float(raw["format"]["duration"]), 3.0, delta=0.12)
        decode = subprocess.run([shutil.which("ffmpeg"), "-v", "error", "-i", str(video), "-f", "null", "-"],
                                capture_output=True, timeout=60)
        self.assertEqual(decode.returncode, 0, decode.stderr.decode())

    def test_faststart_vorschaubild_und_ass_sind_vorhanden(self):
        video = Path(self.result["video"])
        self.assertTrue(video_render._mp4_faststart(video))
        raw = video.read_bytes()
        self.assertLess(raw.index(b"moov"), raw.index(b"mdat"))
        preview = Path(self.result["vorschaubild"])
        self.assertEqual(preview.read_bytes()[:2], b"\xff\xd8")
        ass = Path(self.result["ass"])
        self.assertIn(r"\pos(540,1421)", ass.read_text(encoding="utf-8"))

    def test_ohne_musik_ist_dieselbe_aac_ausgabe_moeglich(self):
        result = self.ohne_musik_result
        self.assertTrue(Path(result["video"]).is_file())
        self.assertAlmostEqual(result["dauer_s"], 1.0, delta=0.01)
        proc = subprocess.run([shutil.which("ffprobe"), "-v", "error", "-select_streams", "a:0",
                               "-show_entries", "stream=codec_name,sample_rate", "-of", "json", result["video"]],
                              check=True, capture_output=True, timeout=30)
        stream = json.loads(proc.stdout)["streams"][0]
        self.assertEqual(stream, {"codec_name": "aac", "sample_rate": "48000"})

    def test_render_ressourcen_und_grenzen_wurden_gemessen(self):
        self.assertGreater(self.result["render_s"], 0)
        self.assertGreater(self.result["max_rss_kb"], 0)
        self.assertLessEqual(self.result["bytes"], video_render.MAX_AUSGABE_BYTES)
        self.assertLessEqual(self.result["dauer_s"], video_render.MAX_DAUER_S)
        self.assertEqual(self.result["timeout_s"], 180)


if __name__ == "__main__":
    unittest.main()
