"""F6: CLI, rechtegebundene Firmenwerkzeuge und Upload eines Renderergebnisses."""

from __future__ import annotations

import asyncio
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from nightshift import cli
from nightshift.config import Company, Settings
from nightshift.ledger import Ledger
from nightshift.tools import build_company_mcp_server, video_enabled
from nightshift.tools import video_tools
from nightshift.zander_client import video_ergebnis_hochladen


class FakeZander:
    def __init__(self):
        self.uploads = []

    def artefakt_hochladen(self, path, **kwargs):
        self.uploads.append({"path": Path(path), **kwargs})
        return {"datei_id": 70 + len(self.uploads), "artefakt_pfad": kwargs["artefakt_pfad"]}


class VideoIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="nightshift-video-integration-")
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.company = Company(slug="demo", path=self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def render_ergebnis(self):
        video = self.workspace / "reel.mp4"
        preview = self.workspace / "reel.jpg"
        ass = self.workspace / "reel.ass"
        video.write_bytes(b"mp4")
        preview.write_bytes(b"\xff\xd8jpeg")
        ass.write_text("[Script Info]", encoding="utf-8")
        return {"video": str(video), "vorschaubild": str(preview), "ass": str(ass), "dauer_s": 3.0}

    def test_upload_helper_legt_mp4_und_jpeg_unter_firmenpfaden_ab(self):
        zander = FakeZander()
        out = video_ergebnis_hochladen(zander, self.render_ergebnis(), self.root, run_id=12)
        self.assertEqual(len(out), 2)
        self.assertEqual([u["artefakt_pfad"] for u in zander.uploads],
                         ["workspace/reel.mp4", "workspace/reel.jpg"])
        self.assertTrue(all(u["run_id"] == 12 for u in zander.uploads))
        outside = self.render_ergebnis()
        outside_path = self.root.parent / f"{self.root.name}-fremd.mp4"
        outside_path.write_bytes(b"fremd")
        self.addCleanup(outside_path.unlink, missing_ok=True)
        outside["video"] = str(outside_path)
        with self.assertRaisesRegex(ValueError, "außerhalb"):
            video_ergebnis_hochladen(zander, outside, self.root)

    def test_cli_render_mit_upload_nutzt_firmenclient_und_gibt_json_aus(self):
        plan = self.workspace / "schnittplan.json"
        plan.write_text("{}", encoding="utf-8")
        result = self.render_ergebnis()
        zander = FakeZander()
        args = SimpleNamespace(plan=str(plan), arbeitsordner=str(self.root), ausgabe=None, timeout=600,
                               upload=True, firma="demo", run_id=8)
        with mock.patch("nightshift.video_render.rendere_schnittplan", return_value=result) as render, \
                mock.patch("nightshift.zander_client.ZanderClient.from_env", return_value=zander) as from_env:
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = cli.cmd_video_render(args)
        self.assertEqual(code, 0)
        self.assertEqual(render.call_args.kwargs["timeout_s"], 600)
        from_env.assert_called_once_with("demo")
        payload = json.loads(stdout.getvalue())
        self.assertEqual(len(payload["uploads"]), 2)
        self.assertEqual(len(zander.uploads), 2)

    def test_cli_parser_kennt_video_render_und_video_analyse(self):
        plan = self.workspace / "plan.json"
        with mock.patch.object(cli, "cmd_video_render", return_value=0) as command, \
                mock.patch.object(cli.sys, "argv", ["nightshift", "video-render", str(plan), "--upload", "--timeout", "90"]):
            with self.assertRaises(SystemExit) as caught:
                cli.main()
        self.assertEqual(caught.exception.code, 0)
        args = command.call_args.args[0]
        self.assertEqual((args.plan, args.upload, args.timeout), (str(plan), True, 90))
        with mock.patch.object(cli, "cmd_video_analyse", return_value=0) as command, \
                mock.patch.object(cli.sys, "argv", ["nightshift", "video-analyse", "workspace/reel.mp4", "--proxy"]):
            with self.assertRaises(SystemExit) as caught:
                cli.main()
        self.assertEqual(caught.exception.code, 0)
        self.assertTrue(command.call_args.args[0].proxy)

    def test_video_recht_registriert_werkzeuge_und_fehlendes_recht_nicht(self):
        self.assertTrue(video_enabled({"werkzeuge": ["lesen", "video"]}))
        self.assertFalse(video_enabled({"werkzeuge": ["lesen"]}))
        for role, expected in (({"werkzeuge": ["video"]}, True), ({"werkzeuge": ["lesen"]}, False), (None, False)):
            with self.subTest(role=role), \
                    mock.patch("nightshift.tools.build_video_tools", return_value=["video-tool"]) as build, \
                    mock.patch("nightshift.tools.create_sdk_mcp_server", side_effect=lambda **kwargs: kwargs):
                server = build_company_mcp_server(Settings(), self.company, Ledger(self.company), role=role)
                self.assertEqual("video-tool" in server["tools"], expected)
                self.assertEqual(build.called, expected)

    def test_firmenwerkzeuge_bleiben_im_ordner_und_geben_relative_pfade(self):
        source = self.workspace / "quelle.mp4"
        source.write_bytes(b"video")
        plan = self.workspace / "plan.json"
        plan.write_text("{}", encoding="utf-8")
        zander = FakeZander()
        tools = {t.name: t for t in video_tools.build_video_tools(self.company, zander)}
        self.assertEqual(set(tools), {"video_analyse", "video_render"})
        with self.assertRaisesRegex(ValueError, "innerhalb"):
            video_tools._firmendatei(self.company, "../fremd.mp4")
        analyse_result = {"format": {"breite": 360}, "szenen": [], "proxy_datei": None}
        with mock.patch.object(video_tools, "analysiere_video", return_value=analyse_result):
            out = asyncio.run(tools["video_analyse"].handler({"datei": "workspace/quelle.mp4", "mit_proxy": False}))
        self.assertEqual(json.loads(out["content"][0]["text"])["format"]["breite"], 360)
        with mock.patch.object(video_tools, "rendere_schnittplan", return_value=self.render_ergebnis()):
            out = asyncio.run(tools["video_render"].handler({"plan": "workspace/plan.json", "upload": True, "run_id": 4}))
        self.assertFalse(out["content"][0]["text"].startswith("ERROR:"), out)
        payload = json.loads(out["content"][0]["text"])
        self.assertEqual(payload["video"], "workspace/reel.mp4")
        self.assertEqual(payload["vorschaubild"], "workspace/reel.jpg")
        self.assertEqual(len(payload["uploads"]), 2)
        self.assertTrue(all(u["run_id"] == 4 for u in zander.uploads))

    def test_firmenwerkzeug_meldet_fehler_ohne_upload_zu_behaupten(self):
        tools = {t.name: t for t in video_tools.build_video_tools(self.company, None)}
        out = asyncio.run(tools["video_render"].handler({"plan": "workspace/fehlt.json", "upload": True, "run_id": 0}))
        self.assertIn("Zander ist nicht verbunden", out["content"][0]["text"])
        source = self.workspace / "quelle.mp4"
        source.write_bytes(b"video")
        with mock.patch.object(video_tools, "analysiere_video", side_effect=RuntimeError("kaputt")):
            out = asyncio.run(tools["video_analyse"].handler({"datei": "workspace/quelle.mp4", "mit_proxy": False}))
        self.assertIn("ERROR: kaputt", out["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
