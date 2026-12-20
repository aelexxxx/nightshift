"""Tests für N4 (Kimi-CLI Retry/Fallback/Übergabe) und N5 (check_inbox-Guard, Fragen-/Aufwands-Deckel).

Run:  python -m unittest tests.test_betrieb_fixes
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from nightshift import engine, kimi_cli, rollen  # noqa: E402
from nightshift.config import Settings, TEMPLATE_DIR  # noqa: E402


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


TRANSIENT_SCRIPT = """#!{python}
import json, os, sys
state = os.environ["ATTEMPT_FILE"]
n = int(open(state).read()) + 1 if os.path.exists(state) else 1
open(state, "w").write(str(n))
args = sys.argv[1:]
if os.environ.get("ALWAYS_FAIL") == "1" or n == 1:
    print(json.dumps({{"role": "assistant", "content": f"Versuch {{n}} gestartet."}}))
    sys.stderr.write("error: failed to run prompt: Prompt turn ended with reason: failed\\n")
    sys.exit(1)
assert "previous Kimi Code CLI turn stopped" in args[1], "RETRY_NOTE fehlt"
print(json.dumps({{"role": "assistant", "content": "Zweiter Versuch erfolgreich."}}))
"""


class FakeZander:
    def __init__(self, role: dict, tasks: list[dict] | None = None):
        self._role = role
        self._tasks = list(tasks or [])
        self.done_calls: list[dict] = []
        self.reports: list[dict] = []

    def heartbeat(self, *args, **kwargs):
        return {"paused": False, "autonomy": "draft"}

    def rolle(self):
        return dict(self._role)

    def sitzungen_offen(self):
        return []

    def claim_tasks(self, limit=5, modus=None):
        return list(self._tasks)

    def start_run(self, **kwargs):
        return 42

    def schritte(self, run_id, steps):
        return True

    def report(self, **kwargs):
        self.reports.append(kwargs)

    def task_done(self, task_id, **kwargs):
        self.done_calls.append({"task_id": task_id, **kwargs})

    def artefakte(self, run_id, uploads):
        return {}

    def gelernt(self, text):
        return None

    def ziele(self, payload):
        return None

    def stand_spiegel(self, *args, **kwargs):
        return None


class KimiRetryAndFallbackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.company = self.tmp / "monnstr"
        shutil.copytree(TEMPLATE_DIR, self.company)
        self.bin = self.tmp / "kimi"
        self.bin.write_text(TRANSIENT_SCRIPT.format(python=sys.executable), encoding="utf-8")
        self.bin.chmod(self.bin.stat().st_mode | stat.S_IEXEC)
        self.home = self.tmp / "home"
        (self.home / "credentials").mkdir(parents=True)
        (self.home / "credentials" / "kimi-code.json").write_text("{}", encoding="utf-8")
        self.attempt_file = self.tmp / "attempts"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_transient_error_retries_and_succeeds(self):
        env = {"KIMI_CLI": str(self.bin), "KIMI_CODE_HOME": str(self.home),
               "ATTEMPT_FILE": str(self.attempt_file), "ALWAYS_FAIL": "0"}
        with mock.patch.dict(os.environ, env):
            out = asyncio.run(kimi_cli.run("Aufgabe", "System", cwd=self.company, zander_mcp=None,
                                           verbose=False, retries=1, retry_delay_s=0))
        self.assertEqual(self.attempt_file.read_text(), "2")
        self.assertEqual(out["transient_error"], "")
        self.assertEqual(out["final_text"], "Zweiter Versuch erfolgreich.")
        self.assertTrue(any("[retry]" in t for t in out["transcript"]))

    def test_transient_error_returns_flag_after_retry_exhausted(self):
        env = {"KIMI_CLI": str(self.bin), "KIMI_CODE_HOME": str(self.home),
               "ATTEMPT_FILE": str(self.attempt_file), "ALWAYS_FAIL": "1"}
        with mock.patch.dict(os.environ, env):
            out = asyncio.run(kimi_cli.run("Aufgabe", "System", cwd=self.company, zander_mcp=None,
                                           verbose=False, retries=1, retry_delay_s=0))
        self.assertEqual(self.attempt_file.read_text(), "2")
        self.assertIn("failed to run prompt", out["transient_error"].lower())

    def test_kimi_abo_failure_routes_to_claude_fallback(self):
        z = FakeZander({"slug": "nightshift/monnstr", "ausfuehrer": "kimi-abo", "anweisung": "Baue."})
        settings = Settings(claude_oauth_token="abo-token", model="claude-sonnet-5-5")
        seen = []

        async def fake_kimi_run(*args, **kwargs):
            return {"final_text": "", "cost_usd": 0.0, "turns": 3, "transcript": ["Schritt 1"],
                    "limit": "", "transient_error": "Kimi: failed to run prompt: Prompt turn ended with reason: failed"}

        async def fake_query(prompt, options):
            seen.append({"prompt": prompt, "model": options.model})
            yield AssistantMessage([TextBlock("Weiter mit Claude")])
            yield ResultMessage(result="Fertig im Fallback", total_cost_usd=0.4, num_turns=5)

        reflect_calls = []

        async def fake_reflect(*args, **kwargs):
            reflect_calls.append(kwargs)
            return {}

        with mock.patch.object(engine.ZanderClient, "from_env", return_value=z), \
                mock.patch.object(engine.kimi_cli, "ready", return_value=(True, "")), \
                mock.patch.object(engine.kimi_cli, "run", fake_kimi_run), \
                mock.patch.object(engine, "query", fake_query), \
                mock.patch.object(engine.selfopt, "reflect", fake_reflect), \
                mock.patch.object(engine.reporting, "send_morning_report", lambda *a, **k: None), \
                mock.patch.object(engine.rollen, "mirror", lambda *a, **k: None):
            meta = asyncio.run(engine.run_night(self.company, settings, verbose=False))

        self.assertEqual(len(seen), 1)
        self.assertIn("transient CLI error", seen[0]["prompt"])
        self.assertEqual(meta["zugang"], "abo")
        self.assertEqual(meta["turns"], 8)
        self.assertFalse(reflect_calls[0].get("kimi"))

    def test_kimi_abo_without_fallback_writes_handover_and_sets_uebergabe(self):
        z = FakeZander({"slug": "nightshift/monnstr", "ausfuehrer": "kimi-abo", "anweisung": "Baue."},
                       tasks=[{"id": 77, "directive": "Prüfe Dämmung"}])
        settings = Settings()  # kein Fallback konfiguriert

        async def fake_kimi_run(*args, **kwargs):
            return {"final_text": "", "cost_usd": 0.0, "turns": 2, "transcript": ["Dämmung analysiert"],
                    "limit": "", "transient_error": "Kimi: failed to run prompt: Prompt turn ended with reason: failed"}

        with mock.patch.object(engine.ZanderClient, "from_env", return_value=z), \
                mock.patch.object(engine.kimi_cli, "ready", return_value=(True, "")), \
                mock.patch.object(engine.kimi_cli, "run", fake_kimi_run):
            with self.assertRaises(RuntimeError):
                asyncio.run(engine.run_night(self.company, settings, verbose=False))

        handovers = list((self.company / "journal").glob("*-uebergabe.md"))
        self.assertEqual(len(handovers), 1)
        self.assertIn("Dämmung analysiert", handovers[0].read_text(encoding="utf-8"))
        self.assertEqual(len(z.done_calls), 1)
        self.assertTrue(z.done_calls[0]["uebergabe"])


class InboxGuardAndQuestionCapTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.company = self.tmp / "monnstr"
        shutil.copytree(TEMPLATE_DIR, self.company)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_capture(self, settings: Settings, role: dict, extra_task: str = ""):
        z = FakeZander(role)
        captured = {}

        async def fake_query(prompt, options):
            captured["prompt"] = prompt
            captured["system_prompt"] = options.system_prompt
            captured["max_turns"] = options.max_turns
            yield ResultMessage(result="Knapper Stand", total_cost_usd=0.0, num_turns=2)

        async def no_reflect(*args, **kwargs):
            return {}

        with mock.patch.object(engine.ZanderClient, "from_env", return_value=z), \
                mock.patch.object(engine, "query", fake_query), \
                mock.patch.object(engine.selfopt, "reflect", no_reflect), \
                mock.patch.object(engine.reporting, "send_morning_report", lambda *a, **k: None), \
                mock.patch.object(engine.rollen, "mirror", lambda *a, **k: None):
            asyncio.run(engine.run_night(self.company, settings, extra_task=extra_task, verbose=False))
        return captured

    def test_no_email_forbids_check_inbox_call(self):
        settings = Settings(claude_oauth_token="abo")
        role = {"slug": "nightshift/monnstr", "anweisung": "Umbau planen."}
        for weekly in (False, True):
            with self.subTest(weekly=weekly), mock.patch.object(engine.goals_mod, "is_review_day", return_value=weekly):
                cap = self._run_capture(settings, role)
                self.assertIn("WEEKLY STRATEGY REVIEW" if weekly else "Tonight's run", cap["prompt"])
                self.assertIn("do NOT call check_inbox", cap["prompt"])
                self.assertIn("do NOT call check_inbox", cap["system_prompt"])

    def test_weekly_review_uses_enabled_inbox(self):
        settings = Settings(claude_oauth_token="abo", smtp_user="test@example.org", smtp_password="test",
                            imap_user="test@example.org", imap_password="test")
        with mock.patch.object(engine.goals_mod, "is_review_day", return_value=True):
            cap = self._run_capture(settings, {"slug": "nightshift/monnstr"})
        self.assertIn("WEEKLY STRATEGY REVIEW", cap["prompt"])
        self.assertIn("check_inbox + get_budget_status", cap["prompt"])

    def test_waiting_questions_inject_warning_and_cap_turns(self):
        settings = Settings(claude_oauth_token="abo")
        role = {
            "slug": "nightshift/monnstr",
            "anweisung": "Umbau planen.",
            "max_schritte": 120,
            "offene_fragen": [
                {"id": 91, "text": "Welches Szenario A/B/C gilt?", "gefragt": 3, "seit_tagen": 5},
            ],
        }
        cap = self._run_capture(settings, role)
        self.assertIn("DO NOT ask again", cap["prompt"])
        self.assertIn("Welches Szenario A/B/C gilt?", cap["prompt"])
        self.assertEqual(cap["max_turns"], rollen.WARTUNGS_MAX_TURNS)

        # Bei neuem Auftrag bleibt max_turns ungedrosselt, Fragen bleiben aber gelistet
        cap_task = self._run_capture(settings, role, extra_task="Erstelle Preisliste")
        self.assertIn("DO NOT ask again", cap_task["prompt"])
        self.assertEqual(cap_task["max_turns"], 120)


if __name__ == "__main__":
    unittest.main()
