"""Tests für die Zander-Anbindung (lokaler HTTP-Server, kein Netz, kein SDK).

Run:  python -m unittest tests.test_zander
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from nightshift.zander_client import ZanderClient, summary_of, task_result, tasks_block  # noqa: E402


class _Handler(BaseHTTPRequestHandler):
    calls: list = []
    responses: dict = {}
    uploads: list = []

    def do_PUT(self):  # noqa: N802 – Name von BaseHTTPRequestHandler
        length = int(self.headers.get("Content-Length") or 0)
        remaining, chunks, digest = length, [], hashlib.sha256()
        while remaining:
            chunk = self.rfile.read(min(256 * 1024, remaining))
            if not chunk:
                break
            chunks.append(len(chunk))
            digest.update(chunk)
            remaining -= len(chunk)
        type(self).uploads.append({"path": self.path, "bytes": length - remaining, "chunks": chunks,
                                   "sha256": digest.hexdigest(), "content_length": self.headers.get("Content-Length"),
                                   "transfer_encoding": self.headers.get("Transfer-Encoding"),
                                   "agent_header": self.headers.get("X-Zander-Agent"),
                                   "auth": self.headers.get("Authorization")})
        status, payload = type(self).responses.get(self.path, (200, {"datei_id": 77, "source_id": 33,
                                                                         "duplicate": False}))
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):  # noqa: N802 – Name von BaseHTTPRequestHandler
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        type(self).calls.append({"path": self.path, "body": body, "auth": self.headers.get("Authorization")})
        status, payload = type(self).responses.get(self.path, (200, {}))
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        type(self).calls.append({"path": path, "query": self.path.partition("?")[2],
                                 "agent_header": self.headers.get("X-Zander-Agent")})
        status, payload = type(self).responses.get(path, (200, {}))
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):  # still
        pass


class ZanderClientTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), _Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        _Handler.calls = []
        _Handler.responses = {}
        _Handler.uploads = []
        self._env = {k: os.environ.get(k) for k in ("ZANDER_URL", "ZANDER_TOKEN", "ZANDER_AGENT")}

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def client(self, company="Meine Firma!"):
        os.environ["ZANDER_URL"] = self.url + "/"
        os.environ["ZANDER_TOKEN"] = "t" * 40
        os.environ["ZANDER_AGENT"] = "nightshift"
        return ZanderClient.from_env(company)

    def test_from_env_needs_url_and_token(self):
        os.environ.pop("ZANDER_URL", None)
        os.environ.pop("ZANDER_TOKEN", None)
        self.assertIsNone(ZanderClient.from_env("x"))
        os.environ["ZANDER_URL"] = "ftp://example.org"
        os.environ["ZANDER_TOKEN"] = "t" * 40
        self.assertIsNone(ZanderClient.from_env("x"))

    def test_agent_slug_per_company(self):
        c = self.client("Meine Firma!")
        self.assertEqual(c.agent, "nightshift/meine-firma")
        self.assertEqual(c.url, self.url)

    def test_heartbeat_sends_agent_and_returns_control(self):
        _Handler.responses["/api/agents/heartbeat"] = (200, {"paused": True, "autonomy": "draft"})
        c = self.client()
        res = c.heartbeat("laeuft", current_task="Nachtlauf", autonomy="full", meta={"company": "x"})
        self.assertTrue(res["paused"])
        call = _Handler.calls[-1]
        self.assertEqual(call["path"], "/api/agents/heartbeat")
        self.assertEqual(call["body"]["agent"], "nightshift/meine-firma")
        self.assertEqual(call["body"]["status"], "laeuft")
        self.assertEqual(call["auth"], "Bearer " + "t" * 40)

    def test_run_report_and_tasks(self):
        _Handler.responses["/api/agents/runs"] = (201, {"run_id": 7})
        _Handler.responses["/api/agents/tasks/claim"] = (200, {"tasks": [{"id": 3, "directive": "Kosten ausweisen", "project": {"id": 1, "title": "Nightshift"}}, {"id": None}]})
        c = self.client()
        self.assertEqual(c.start_run(external_id="firma:2026-01-01", title="Nachtlauf"), 7)
        tasks = c.claim_tasks()
        self.assertEqual([t["id"] for t in tasks], [3])
        c.report(run_id=7, external_id="firma:2026-01-01", summary="ok", report="# Bericht", cost_usd=0.123456, turns=5, grade="8")
        body = _Handler.calls[-1]["body"]
        self.assertEqual(body["run_id"], 7)
        self.assertEqual(body["cost_usd"], 0.1235)
        self.assertEqual(body["grade"], 8.0)
        c.task_done(3, result="erledigt", run_id=7)
        self.assertEqual(_Handler.calls[-1]["path"], "/api/agents/tasks/3/done")

    def test_streaming_upload_ueber_5_mb_und_artefakt_verknuepfung(self):
        c = self.client()
        _Handler.responses["/api/agents/artefakte/verknuepfen"] = (200, {"datei_id": 77, "fassungen": 1})
        with tempfile.TemporaryDirectory(prefix="nightshift-upload-") as tmp:
            path = Path(tmp) / "clip groß.mp4"
            payload = bytes(range(256)) * (25 * 1024)  # 6,25 MiB, ohne Base64 im RAM des Clients
            path.write_bytes(payload)
            out = c.artefakt_hochladen(path, artefakt_pfad="workspace/video/clip.mp4", titel="Reel",
                                       zusammenfassung="Mit Untertiteln", run_id=9)
        self.assertEqual(out["datei_id"], 77)
        self.assertEqual(out["source_id"], 33)
        self.assertEqual(out["artefakt"], {"datei_id": 77, "fassungen": 1})
        upload = _Handler.uploads[0]
        self.assertEqual(upload["path"], "/api/upload/clip%20gro%C3%9F.mp4")
        self.assertEqual(upload["bytes"], 6 * 1024 * 1024 + 256 * 1024)
        self.assertEqual(upload["content_length"], str(len(payload)))
        self.assertIsNone(upload["transfer_encoding"])
        self.assertEqual(upload["agent_header"], "nightshift/meine-firma")
        self.assertEqual(upload["auth"], "Bearer " + "t" * 40)
        self.assertEqual(upload["sha256"], hashlib.sha256(payload).hexdigest())
        self.assertGreater(len(upload["chunks"]), 1)
        link = _Handler.calls[-1]
        self.assertEqual(link["path"], "/api/agents/artefakte/verknuepfen")
        self.assertEqual(link["body"], {"agent": "nightshift/meine-firma", "datei_id": 77,
                                       "pfad": "workspace/video/clip.mp4", "titel": "Reel",
                                       "zusammenfassung": "Mit Untertiteln", "run_id": 9})

    def test_upload_fehler_und_unsicherer_artefaktpfad_sind_nicht_erfolgreich(self):
        c = self.client()
        with tempfile.TemporaryDirectory(prefix="nightshift-upload-") as tmp:
            path = Path(tmp) / "clip.mp4"
            path.write_bytes(b"x" * 32)
            with self.assertRaisesRegex(ValueError, "relativer Pfad"):
                c.artefakt_hochladen(path, artefakt_pfad="../fremd.mp4")
            _Handler.responses["/api/upload/clip.mp4"] = (413, {"error": "zu groß"})
            with self.assertRaisesRegex(RuntimeError, "HTTP 413"):
                c.artefakt_hochladen(path)
        self.assertEqual(_Handler.calls, [])

    def test_abschnitt_sitzung_als_unterkonto(self):
        c = self.client()
        sitzung = {"id": 8, "abschnitt_id": 17}
        _Handler.responses["/api/sitzungen/offen"] = (200, {"items": [sitzung, None, {}]})
        _Handler.responses["/api/sitzungen/beanspruchen"] = (200, {"sitzung": sitzung, "auftrag": "Text"})
        self.assertEqual(c.sitzungen_offen(), [sitzung])
        self.assertEqual(_Handler.calls[-1]["agent_header"], c.agent)
        res = c.sitzung_beanspruchen(8, abo="a", geraet="g", schluessel="s")
        self.assertEqual(res, {"sitzung": sitzung, "auftrag": "Text"})
        self.assertEqual(_Handler.calls[-1]["body"], {"id": 8, "abo": "a", "geraet": "g",
                                                       "schluessel": "s", "agent": c.agent})
        c.sitzung_melden(8, "fertig", pr="https://github.com/x/y/pull/9", protokoll="Tests grün")
        self.assertEqual(_Handler.calls[-1]["path"], "/api/sitzungen")
        self.assertEqual(_Handler.calls[-1]["body"], {"id": 8, "zustand": "fertig", "agent": c.agent,
                                                       "pr": "https://github.com/x/y/pull/9", "protokoll": "Tests grün"})

    def test_sitzung_vergeben_oder_nicht_erreichbar(self):
        c = self.client()
        _Handler.responses["/api/sitzungen/beanspruchen"] = (200, {"sitzung": None})
        self.assertIsNone(c.sitzung_beanspruchen()["sitzung"])
        self.assertNotIn("id", _Handler.calls[-1]["body"])
        _Handler.responses["/api/sitzungen/beanspruchen"] = (400, {"error": "vergeben"})
        self.assertIsNone(c.sitzung_beanspruchen(8)["sitzung"])
        _Handler.responses["/api/sitzungen"] = (403, {})
        self.assertIsNone(c.sitzung_melden(8, "fehler", grund="Git"))
        self.assertEqual(_Handler.calls[-1]["body"]["grund"], "Git")

    def test_schritte_with_check_and_old_zander(self):
        """ICM5n: `pruefung` geht mit; lehnt Zander den Stapel ab, gehen die Schritte ohne sie hinaus."""
        c = self.client()
        step = {"art": "ergebnis", "titel": "Prüfung 01", "tool_use_id": "pruefung:01", "pruefung": "pass"}
        _Handler.responses["/api/agents/runs/7/schritte"] = (200, {"gespeichert": 1})
        self.assertTrue(c.schritte(7, [step]))
        self.assertEqual(_Handler.calls[-1]["body"]["schritte"][0]["pruefung"], "pass")
        # Zander lehnt den Stapel ab: Schritte gehen ohne pruefung hinaus, der Lauf hält nicht an
        _Handler.calls = []
        _Handler.responses["/api/agents/runs/7/schritte"] = (400, {"error": "unbekannt"})
        self.assertFalse(c.schritte(7, [step]))
        self.assertEqual(len(_Handler.calls), 2)
        self.assertNotIn("pruefung", _Handler.calls[1]["body"]["schritte"][0])
        # ohne pruefung: ein einziger Versuch, unverändert
        _Handler.calls = []
        self.assertFalse(c.schritte(7, [{"art": "denken", "titel": "x"}]))
        self.assertEqual(len(_Handler.calls), 1)
        self.assertFalse(c.schritte(None, [step]))

    def test_errors_never_raise(self):
        _Handler.responses["/api/agents/heartbeat"] = (403, {"error": "Agent passt nicht zum Token"})
        c = self.client()
        self.assertEqual(c.heartbeat(), {})
        os.environ["ZANDER_URL"] = "http://127.0.0.1:9"  # nichts lauscht
        dead = ZanderClient.from_env("x")
        self.assertEqual(dead.claim_tasks(), [])
        self.assertIsNone(dead.start_run(external_id="a", title="b"))

    def test_prompt_block_and_summary(self):
        block = tasks_block([{"id": 3, "directive": "Bitte\nKosten   ausweisen", "project": {"title": "Nightshift"}}])
        self.assertIn("[zander-task 3] Bitte Kosten ausweisen (project: Nightshift)", block)
        self.assertEqual(tasks_block([]), "")
        self.assertEqual(summary_of("# Morning Report\n\n- Tests erweitert\n- Fehler behoben\n- Rest"), "Morning Report Tests erweitert Fehler behoben")
        self.assertEqual(summary_of("x", {"summary": "Reflexion"}), "Reflexion")

    def test_report_keeps_category_and_reason(self):
        """N1: Fragen und Aufgaben mit Kategorie und Grund gehen unverändert an Zander; Text ohne Kategorie bleibt
        erlaubt; die lokalen Entscheidungen verlassen Nightshift nicht."""
        c = self.client()
        fragen = [{"text": "Darf ich 20 € für die Domain ausgeben?", "kategorie": "geld", "grund": "Nur Alex gibt Geld aus."},
                  "Weiter mit Kelly?"]
        aufgaben = [{"titel": "API-Schlüssel anlegen", "text": "bei GitHub", "faellig": "2026-12-20",
                     "kategorie": "zugang", "grund": "Nur Alex hat das Konto."}]
        c.report(run_id=7, external_id="x", struktur={"fragen_an_alex": fragen, "aufgaben_fuer_alex": aufgaben,
                                                      "entscheidungen": {"5": "Quellen zuerst"}})
        body = _Handler.calls[-1]["body"]
        self.assertEqual(body["fragen_an_alex"], fragen)
        self.assertEqual(body["aufgaben_fuer_alex"], aufgaben)
        self.assertNotIn("entscheidungen", body)
        self.assertEqual(body["agent"], "nightshift/meine-firma")        # immer das Konto der Firma

    def test_claimed_question_carries_art(self):
        _Handler.responses["/api/agents/tasks/claim"] = (200, {"tasks": [
            {"id": 4, "art": "frage", "directive": "Deine Frage zur eigenen Arbeit: Welche Quellen?"}]})
        tasks = self.client().claim_tasks()
        self.assertEqual(tasks[0]["art"], "frage")
        block = tasks_block(tasks)
        self.assertIn("[zander-task 4] (YOUR OWN QUESTION", block)
        self.assertIn("kategorie", block)
        self.assertNotIn("YOUR OWN QUESTION", tasks_block([{"id": 5, "art": "auftrag", "directive": "x"}]))

    def test_task_result_prefers_decision_of_own_question(self):
        struktur = {"entscheidungen": {"4": " Primärquellen zuerst. "}}
        self.assertEqual(task_result({"id": 4, "art": "frage"}, struktur, "Bericht"), "Primärquellen zuerst.")
        self.assertEqual(task_result({"id": 4, "art": "frage"}, {}, "Bericht"), "Bericht")
        self.assertEqual(task_result({"id": 4, "art": "frage"}, {"entscheidungen": "kaputt"}, "Bericht"), "Bericht")
        self.assertEqual(task_result({"id": 4, "art": "auftrag"}, struktur, "Bericht"), "Bericht")
        self.assertEqual(task_result({"id": 4}, struktur, "Bericht"), "Bericht")

    def test_role_steps_and_on_demand_claim(self):
        c = self.client("zander-mi")
        _Handler.responses["/api/agents/rolle"] = (200, {"slug": "nightshift/zander-mi", "anweisung": "## Auftrag"})
        _Handler.responses["/api/agents/rollen"] = (200, {"rollen": [{"firma": "zander-mi"}, {"x": 1}]})
        self.assertEqual(c.rolle()["anweisung"], "## Auftrag")
        get = [x for x in _Handler.calls if x["path"] == "/api/agents/rolle"][0]
        self.assertEqual(get["agent_header"], "nightshift/zander-mi")
        self.assertIn("agent=nightshift%2Fzander-mi", get["query"])
        self.assertEqual([r["firma"] for r in c.rollen()], ["zander-mi"])
        _Handler.responses["/api/agents/rolle"] = (404, {"error": "nicht da"})
        self.assertIsNone(c.rolle())
        c.schritte(7, [{"art": "werkzeug", "titel": "Read"}])
        c.schritte(None, [{"titel": "ohne Lauf"}])
        c.claim_tasks(3, modus="sofort")
        c.start_run(external_id="x", title="t", modus="auftrag")
        posts = {x["path"]: x["body"] for x in _Handler.calls if "body" in x}
        self.assertEqual(posts["/api/agents/runs/7/schritte"]["schritte"][0]["titel"], "Read")
        self.assertEqual(posts["/api/agents/tasks/claim"]["modus"], "sofort")
        self.assertEqual(posts["/api/agents/runs"]["modus"], "auftrag")


if __name__ == "__main__":
    unittest.main()
