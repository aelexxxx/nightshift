"""Ausführer „kimi-abo“: Kimi Code CLI als Unterprozess (hier eine Attrappe, die stream-json schreibt), Zander als MCP
ohne Schlüssel in der Datei, Schritte an Zander, Limit als Übergabe.

Run:  python -m unittest tests.test_kimi_cli
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from nightshift import kimi_cli  # noqa: E402

FAKE = """#!{python}
import json, os, sys
args = sys.argv[1:]
cfg = json.load(open(os.path.join(os.getcwd(), ".kimi-code", "mcp.json")))
entry = cfg["mcpServers"]["zander"]
assert "Authorization" not in json.dumps(cfg), "Schlüssel in der Datei"
assert os.environ.get(entry["bearerTokenEnvVar"]) == "geheim", "Schlüssel fehlt in der Umgebung"
assert "GITHUB_TOKEN" not in os.environ
assert args[0] == "-p" and "Your role" in args[1] and "--output-format" in args
if "LIMIT" in args[1]:
    sys.stderr.write("Error: usage limit reached (429)\\n")
    sys.exit(1)
print(json.dumps({{"role": "assistant", "content": "Ich baue die Seite.", "tool_calls": [{{"id": "c1",
                  "type": "function", "function": {{"name": "Shell", "arguments": "{{\\"command\\": \\"python build.py\\"}}"}}}}]}}))
print(json.dumps({{"role": "assistant", "content": None, "tool_calls": [{{"id": "c2", "type": "function",
                  "function": {{"name": "zander_erzeugnis_abgeben", "arguments": "{{\\"art\\": \\"seite\\"}}"}}}}]}}))
print("kein json")
print(json.dumps({{"role": "tool", "content": "geheime Ausgabe"}}))
print(json.dumps({{"role": "assistant", "content": "Fertig: Seite abgegeben."}}))
print(json.dumps({{"type": "session.resume_hint", "session_id": "s1", "content": "To resume this session: kimi -r s1"}}))
"""


class Recorder:
    def __init__(self):
        self.steps = []

    def _add(self, step):
        self.steps.append(step)


class KimiCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.bin = self.tmp / "kimi"
        self.bin.write_text(FAKE.format(python=sys.executable))
        self.bin.chmod(self.bin.stat().st_mode | stat.S_IEXEC)
        self.home = self.tmp / "home"
        (self.home / "credentials").mkdir(parents=True)
        (self.home / "credentials" / "kimi-code.json").write_text("{}")
        self.cwd = self.tmp / "firma"
        self.cwd.mkdir()
        self.env = mock.patch.dict(os.environ, {"KIMI_CLI": str(self.bin), "KIMI_CODE_HOME": str(self.home),
                                                "GITHUB_TOKEN": "ghp_nie"})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_ready_needs_login(self):
        self.assertTrue(kimi_cli.ready()[0])
        (self.home / "credentials" / "kimi-code.json").unlink()
        ok, why = kimi_cli.ready()
        self.assertFalse(ok)
        self.assertIn("kimi login", why)

    def test_run_streams_steps_and_cleans_up(self):
        rec = Recorder()
        zander = {"type": "http", "url": "https://z.test/mcp",
                  "headers": {"Authorization": "Bearer geheim", "X-Zander-Agent": "nightshift/werkstatt"}}
        out = asyncio.run(kimi_cli.run("Baue die Seite", "Du bist die Werkstatt.", cwd=self.cwd, zander_mcp=zander,
                                       verbose=False, recorder=rec))
        self.assertEqual(out["final_text"], "Fertig: Seite abgegeben.")
        self.assertEqual(out["turns"], 2)
        self.assertFalse(out["limit"])
        self.assertEqual([s["art"] for s in rec.steps], ["denken", "werkzeug", "werkzeug", "denken"])
        self.assertIn("python build.py", rec.steps[1]["titel"])
        self.assertNotIn("geheime Ausgabe", json.dumps(out))
        self.assertFalse((self.cwd / ".kimi-code" / "mcp.json").exists())

    def test_limit_is_reported_not_raised(self):
        out = asyncio.run(kimi_cli.run("LIMIT", "x", cwd=self.cwd,
                                       zander_mcp={"url": "https://z.test/mcp",
                                                   "headers": {"Authorization": "Bearer geheim"}},
                                       verbose=False))
        self.assertIn("limit", out["limit"].lower())

    def test_cancel_kills_kimi(self):
        slow = self.tmp / "kimi-langsam"
        slow.write_text(f"#!{sys.executable}\nimport time, os\nopen(os.environ['PIDFILE'], 'w').write(str(os.getpid()))\n"
                        "time.sleep(60)\n")
        slow.chmod(slow.stat().st_mode | stat.S_IEXEC)
        pidfile = self.tmp / "pid"

        async def main():
            with mock.patch.dict(os.environ, {"KIMI_CLI": str(slow), "PIDFILE": str(pidfile)}):
                task = asyncio.create_task(kimi_cli.run("x", "y", cwd=self.cwd, zander_mcp=None, verbose=False))
                await asyncio.sleep(1.0)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                await asyncio.sleep(0.3)

        asyncio.run(main())
        pid = int(pidfile.read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_parse_variants(self):
        ev = kimi_cli.parse_line(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "Hallo"}, {"type": "tool_call", "name": "Read", "arguments": "{\"path\": \"a.md\"}"}]}}))
        self.assertEqual(ev["texte"], ["Hallo"])
        self.assertEqual(ev["werkzeuge"], [("Read", {"path": "a.md"})])
        self.assertEqual(kimi_cli.parse_line("{kaputt")["texte"], [])
        self.assertIn("quota", kimi_cli.parse_line(json.dumps({"error": {"message": "quota exceeded"}}))["fehler"])


if __name__ == "__main__":
    unittest.main()


class WerkstattAbgabeTest(unittest.TestCase):
    def test_packs_folder_without_junk_and_posts(self):
        import io
        import tarfile
        from nightshift import werkstatt_abgabe
        tmp = Path(tempfile.mkdtemp())
        (tmp / "src").mkdir()
        (tmp / "src" / "app.js").write_text("console.log(1)")
        (tmp / "package.json").write_text("{}")
        (tmp / "node_modules" / "x").mkdir(parents=True)
        (tmp / "node_modules" / "x" / "i.js").write_text("x")
        (tmp / ".env").write_text("GEHEIM=1")
        (tmp / ".git").mkdir()
        (tmp / ".git" / "HEAD").write_text("ref")
        sent = {}

        class R:
            status_code = 201

            def json(self):
                return {"erzeugnis": 2, "gebaut": "läuft"}

        def post(url, json=None, headers=None, timeout=None):
            sent.update(url=url, body=json, headers=headers)
            return R()

        env = {"ZANDER_URL": "https://z.test", "ZANDER_MCP_TOKEN": "geheim", "ZANDER_MCP_AGENT": "nightshift/werkstatt"}
        with mock.patch.dict(os.environ, env), mock.patch.object(werkstatt_abgabe.requests, "post", post):
            code = werkstatt_abgabe.main(["--erzeugnis", "2", "--ordner", str(tmp), "--laufzeit", "node",
                                          "--start", "node src/app.js", "--port", "3000",
                                          "--geheimnis", "ADMIN_PASSWORT", "--datenbank"])
        self.assertEqual(code, 0)
        self.assertEqual(sent["url"], "https://z.test/api/agents/werkstatt/programm")
        self.assertEqual(sent["headers"]["X-Zander-Agent"], "nightshift/werkstatt")
        body = sent["body"]
        self.assertTrue(body["datenbank"])
        self.assertEqual(body["geheimnisse"], ["ADMIN_PASSWORT"])
        import base64
        names = tarfile.open(fileobj=io.BytesIO(base64.b64decode(body["archiv_b64"])), mode="r:gz").getnames()
        self.assertEqual(sorted(names), ["package.json", "src/app.js"])
