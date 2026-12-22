"""Betrieb auf dem Server: Kimi-Rückfall bei Abo-Limit, Zander-MCP aus der Umgebung, Kosten mit Abo.

Run:  python -m unittest tests.test_server
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from nightshift import engine  # noqa: E402
from nightshift.config import TEMPLATE_DIR, Settings  # noqa: E402


# Attrappen mit denselben Klassennamen wie im Agent SDK (engine prüft type(message).__name__)
@dataclass
class TextBlock:
    text: str


@dataclass
class AssistantMessage:
    content: list = field(default_factory=list)
    error: str | None = None


@dataclass
class ResultMessage:
    result: str = ""
    total_cost_usd: float = 0.0
    num_turns: int = 0
    is_error: bool = False
    api_error_status: int | None = None


@dataclass
class RateLimitInfo:
    status: str
    rate_limit_type: str | None = None


@dataclass
class RateLimitEvent:
    rate_limit_info: RateLimitInfo


class LimitDetectionTest(unittest.TestCase):
    def test_signals(self):
        self.assertTrue(engine.hits_limit(RateLimitEvent(RateLimitInfo("rejected", "five_hour"))))
        self.assertFalse(engine.hits_limit(RateLimitEvent(RateLimitInfo("allowed_warning", "five_hour"))))
        self.assertTrue(engine.hits_limit(AssistantMessage(error="rate_limit")))
        self.assertFalse(engine.hits_limit(AssistantMessage(error="server_error")))
        self.assertTrue(engine.hits_limit(ResultMessage(is_error=True, api_error_status=429)))
        self.assertTrue(engine.hits_limit(ResultMessage(is_error=True, result="Claude usage limit reached")))
        self.assertFalse(engine.hits_limit(ResultMessage(result="fertig")))


class SettingsTest(unittest.TestCase):
    def test_fallback_env_and_subscription(self):
        s = Settings(allow_paid_models=True, claude_oauth_token="abo", kimi_api_token="sk-kimi")
        self.assertTrue(s.subscription and s.fallback_ready)
        env = s.fallback_env()
        self.assertEqual(env["ANTHROPIC_BASE_URL"], "https://api.moonshot.ai/anthropic")
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], "sk-kimi")
        self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], "")
        self.assertEqual(env["ANTHROPIC_DEFAULT_SONNET_MODEL"], "kimi-k3.1-pro")
        self.assertFalse(Settings(allow_paid_models=True, anthropic_api_key="k", claude_oauth_token="abo").subscription)

    def test_zander_mcp_from_env(self):
        with mock.patch.dict(os.environ, {"ZANDER_URL": "https://zander.example/", "ZANDER_TOKEN": "t" * 40}):
            server = engine.zander_mcp_server()
        self.assertEqual(server["url"], "https://zander.example/mcp")
        self.assertEqual(server["headers"]["Authorization"], "Bearer " + "t" * 40)
        self.assertNotIn("X-Zander-Agent", server["headers"])
        with mock.patch.dict(os.environ, {"ZANDER_URL": "https://zander.example/", "ZANDER_TOKEN": "t" * 40,
                                          "ZANDER_AGENT": "nightshift"}):
            server = engine.zander_mcp_server("zander-mi")
        self.assertEqual(server["headers"]["X-Zander-Agent"], "nightshift/zander-mi")
        with mock.patch.dict(os.environ, {"ZANDER_URL": "", "ZANDER_TOKEN": ""}):
            self.assertIsNone(engine.zander_mcp_server())


class ZanderMcpFileTest(unittest.TestCase):
    """N1: Fragen stellt immer das Konto der Firma, auch wenn `mcp.json` den Hauptschlüssel einträgt."""

    def test_zander_entry_from_mcp_json_gets_company_account(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            company = tmp / "zander-mi"
            company.mkdir()
            (company / "mcp.json").write_text(
                '{"mcpServers": {"zander": {"type": "http", "url": "https://z/mcp",'
                ' "headers": {"Authorization": "Bearer haupt"}}}}', encoding="utf-8")
            env = {"ZANDER_URL": "https://zander.example/", "ZANDER_TOKEN": "t" * 40, "ZANDER_AGENT": "nightshift"}
            from nightshift.config import Company
            with mock.patch.dict(os.environ, env), mock.patch.object(engine, "REPO_ROOT", tmp):
                server = engine._load_external_mcp_servers(Company(slug="zander-mi", path=company))["zander"]
            self.assertEqual(server["headers"], {"Authorization": "Bearer haupt", "X-Zander-Agent": "nightshift/zander-mi"})
            self.assertEqual(server["url"], "https://z/mcp")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class FallbackRunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.company = self.tmp / "testprojekt"
        shutil.copytree(TEMPLATE_DIR, self.company)
        self._env = mock.patch.dict(os.environ, {"ZANDER_URL": "", "ZANDER_TOKEN": ""})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, settings, sessions):
        calls = []

        async def fake_query(prompt, options):
            calls.append({"prompt": prompt, "model": options.model, "env": dict(options.env)})
            for message in sessions.pop(0):
                yield message

        async def no_reflection(*args, **kwargs):
            calls.append({"reflect_env": kwargs.get("env")})
            return {}

        with mock.patch.object(engine, "query", fake_query), \
                mock.patch.object(engine.selfopt, "reflect", no_reflection), \
                mock.patch.object(engine.reporting, "send_morning_report", lambda *a, **k: None):
            meta = asyncio.run(engine.run_night(self.company, settings, verbose=False))
        return meta, calls

    def test_subscription_limit_falls_back_to_kimi(self):
        settings = Settings(allow_paid_models=True, claude_oauth_token="abo", kimi_api_token="sk-kimi", model="claude-sonnet-5-5")
        sessions = [
            [AssistantMessage([TextBlock("Plane die Nacht")]), RateLimitEvent(RateLimitInfo("rejected", "five_hour")),
             ResultMessage(result="", total_cost_usd=1.5, is_error=True, api_error_status=429)],
            [AssistantMessage([TextBlock("Weiter mit Kimi")]), ResultMessage(result="Bericht", total_cost_usd=0.2, num_turns=7)],
        ]
        meta, calls = self._run(settings, sessions)
        self.assertEqual(calls[0]["model"], "claude-sonnet-5-5")
        self.assertEqual(calls[1]["model"], "kimi-k3.1-pro")
        self.assertEqual(calls[1]["env"]["ANTHROPIC_AUTH_TOKEN"], "sk-kimi")
        self.assertIn("usage limit", calls[1]["prompt"])
        self.assertEqual(calls[2]["reflect_env"]["ANTHROPIC_BASE_URL"], "https://api.moonshot.ai/anthropic")
        # der Abo-Teil zählt nicht, nur Kimi
        self.assertEqual(meta["zugang"], "kimi")
        self.assertAlmostEqual(meta["cost_usd"], 0.2)

    def test_subscription_cost_is_only_equivalent(self):
        settings = Settings(claude_oauth_token="abo", model="claude-sonnet-5-5")
        meta, _ = self._run(settings, [[ResultMessage(result="Bericht", total_cost_usd=3.0, num_turns=12)]])
        self.assertEqual(meta["zugang"], "abo")
        self.assertEqual(meta["cost_usd"], 0.0)
        self.assertEqual(meta["gegenwert_usd"], 3.0)

    def test_abo_stops_at_limit_despite_old_keys(self):
        settings = Settings(claude_oauth_token="abo", anthropic_api_key="api", kimi_api_token="old",
                            openrouter_api_key="old", openrouter_model="moonshotai/kimi")
        self.assertTrue(settings.subscription)
        self.assertFalse(settings.fallback_ready or settings.openrouter_ready)
        with self.assertRaises(RuntimeError):
            self._run(settings, [[RateLimitEvent(RateLimitInfo("rejected", "seven_day"))]])
        _, calls = self._run(settings, [[ResultMessage(result="ok", total_cost_usd=1.2)]])
        env = calls[0]["env"]
        self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], "abo")
        self.assertEqual(env["ANTHROPIC_BASE_URL"], "https://api.anthropic.com")
        for key in ("OPENROUTER_API_KEY", "KIMI_API_TOKEN", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"):
            self.assertEqual(env[key], "")

    def test_server_forbids_paid_opt_in_with_zander(self):
        from nightshift import config
        with mock.patch.object(config, "load_dotenv"), mock.patch.dict(os.environ, {
                "ZANDER_URL": "https://example.test", "NIGHTSHIFT_ALLOW_PAID_MODELS": "1",
                "OPENROUTER_API_KEY": "old"}, clear=True):
            self.assertFalse(config.load_settings().allow_paid_models)

    def test_reflection_uses_same_subscription(self):
        from nightshift.config import load_company
        journal = self.company / "journal" / "today.md"
        seen = []

        async def fake_query(prompt, options):
            seen.append(options.env)
            yield ResultMessage(result="{}")

        with mock.patch.object(engine.selfopt, "query", fake_query):
            for oauth in ("", "abo"):
                settings = Settings(claude_oauth_token=oauth, anthropic_api_key="old", kimi_api_token="old")
                asyncio.run(engine.selfopt.reflect(settings, load_company(self.company), journal,
                                                   env={"ANTHROPIC_AUTH_TOKEN": "old"}))
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["CLAUDE_CODE_OAUTH_TOKEN"], "abo")
        self.assertEqual(seen[0]["ANTHROPIC_AUTH_TOKEN"], "")

    def test_limit_without_fallback_fails_loudly(self):
        settings = Settings(claude_oauth_token="abo", model="claude-sonnet-5-5")
        with self.assertRaises(RuntimeError):
            self._run(settings, [[RateLimitEvent(RateLimitInfo("rejected", "seven_day"))]])


if __name__ == "__main__":
    unittest.main()


class SchedulerStartTest(unittest.TestCase):
    def test_restart_after_slot_skips_today(self):
        from datetime import datetime
        from nightshift import scheduler
        settings = Settings(run_at="02:00")
        companies = [Path("/x/ergodicity"), Path("/x/zander-mi")]
        with mock.patch.object(scheduler, "list_companies", lambda: companies), \
                mock.patch.dict(os.environ, {"NIGHTSHIFT_CATCH_UP": ""}):
            evening = scheduler.missed_today(settings, datetime(2026, 11, 23, 23, 49))
            self.assertEqual(evening, {("ergodicity", "2026-11-23"), ("zander-mi", "2026-11-23")})
            between = scheduler.missed_today(settings, datetime(2026, 11, 24, 2, 10))
            self.assertEqual(between, {("ergodicity", "2026-11-24")})   # zander-mi kommt um 02:20 noch dran
            self.assertEqual(scheduler.missed_today(settings, datetime(2026, 11, 24, 0, 30)), set())
            with mock.patch.dict(os.environ, {"NIGHTSHIFT_CATCH_UP": "1"}):
                self.assertEqual(scheduler.missed_today(settings, datetime(2026, 11, 23, 23, 49)), set())


class SecretCleanupTest(unittest.TestCase):
    def test_wrapped_token_is_joined(self):
        from nightshift.config import clean_secrets
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-abc\n def", "ZANDER_TOKEN": "zt_ok"}):
            clean_secrets()
            self.assertEqual(os.environ["CLAUDE_CODE_OAUTH_TOKEN"], "sk-ant-oat01-abcdef")
            self.assertEqual(os.environ["ZANDER_TOKEN"], "zt_ok")


class DaemonSkipTest(unittest.TestCase):
    def test_manual_run_today_is_not_repeated(self):
        from datetime import date
        from nightshift import scheduler
        tmp = Path(tempfile.mkdtemp())
        try:
            company = tmp / "ergodicity"
            (company / "journal").mkdir(parents=True)
            (company / "journal" / f"{date.today().isoformat()}.md").write_text("# von Hand")
            started = []

            async def fake_run(path, settings):
                started.append(path.name)
                return {}

            async def stop(_seconds):
                raise asyncio.CancelledError

            with mock.patch.object(scheduler, "list_companies", lambda: [company]), \
                    mock.patch.object(scheduler, "missed_today", lambda s, n: set()), \
                    mock.patch.object(scheduler, "_target_time", lambda s, i, d, at=None: __import__("datetime").datetime.min), \
                    mock.patch.object(scheduler, "run_night", fake_run), \
                    mock.patch.object(scheduler.asyncio, "sleep", stop):
                with self.assertRaises(asyncio.CancelledError):
                    asyncio.run(scheduler.daemon(Settings()))
            self.assertEqual(started, [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class StructuredReportTest(unittest.TestCase):
    def test_file_is_read_and_sent(self):
        from nightshift import zander_client
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "2026-11-27.zander.json").write_text(
                '{"ergebnisse": [{"text": "Bei Wiederholung zählt das Zeitmittel.", "art": "wissen"}],'
                ' "fragen_an_alex": ["Weiter mit Kelly?"], "unbekannt": 1}', encoding="utf-8")
            data = zander_client.load_structured(tmp, "2026-11-27")
            self.assertEqual(set(data), {"ergebnisse", "fragen_an_alex"})
            self.assertEqual(zander_client.load_structured(tmp, "2026-11-28"), {})
            (tmp / "2026-11-30.zander.json").write_text(
                '{"entscheidungen": {"5": "Quellen zuerst"}, "fragen_an_alex": [{"text": "Geld?", "kategorie": "geld",'
                ' "grund": "Nur er zahlt."}]}', encoding="utf-8")
            both = zander_client.load_structured(tmp, "2026-11-30")
            self.assertEqual(both["entscheidungen"], {"5": "Quellen zuerst"})
            self.assertEqual(both["fragen_an_alex"][0]["kategorie"], "geld")
            (tmp / "2026-11-29.zander.json").write_text("kein json", encoding="utf-8")
            self.assertEqual(zander_client.load_structured(tmp, "2026-11-29"), {})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        sent = {}
        client = zander_client.ZanderClient.__new__(zander_client.ZanderClient)
        client._post = lambda path, body: sent.update(body) or {"ok": True}
        client.report(run_id=1, external_id="x", summary="kurz", struktur={**data, "betrieb": {"turns": 3}})
        self.assertEqual(sent["fragen_an_alex"], ["Weiter mit Kelly?"])
        self.assertEqual(sent["betrieb"], {"turns": 3})
        self.assertIn("journal/2026-11-27.zander.json", zander_client.REPORT_NOTE.format(today="2026-11-27"))
