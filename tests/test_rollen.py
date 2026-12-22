"""Nightshift als Arbeitsmodus einer Rolle aus Zander: Rolle laden, Unteragenten, Schritte, Lauf auf Abruf,
Gelerntes, Spiegel, Firmen aus Zander, Nachtzeit je Rolle.

Run:  python -m unittest tests.test_rollen
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import unittest
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from nightshift import engine, rollen, scheduler  # noqa: E402
from nightshift.config import TEMPLATE_DIR, Settings  # noqa: E402


@dataclass
class TextBlock:
    text: str


@dataclass
class ToolUseBlock:
    name: str
    input: dict = field(default_factory=dict)
    id: str = ""


@dataclass
class ToolResultBlock:
    tool_use_id: str
    content: object = None
    is_error: bool | None = None


@dataclass
class AssistantMessage:
    content: list = field(default_factory=list)
    error: str | None = None
    parent_tool_use_id: str | None = None


@dataclass
class UserMessage:
    content: object = ""
    parent_tool_use_id: str | None = None


@dataclass
class ResultMessage:
    result: str = ""
    total_cost_usd: float = 0.0
    num_turns: int = 0
    is_error: bool = False
    api_error_status: int | None = None


ROLE = {"slug": "nightshift/testprojekt", "titel": "Testprojekt", "aktiv": True,
        "anweisung": "## Auftrag\nZander verbessern.\n\n## Gelernt\n- Belege zuerst",
        "unteragenten": [{"name": "forschung", "beschreibung": "Quellen lesen", "anweisung": "Lies Quellen.",
                          "modell": "gpt-x"}],
        "zustaendig": [{"id": 51, "titel": "Zander und Mi"}], "max_schritte": 30}


class FakeZander:
    def __init__(self, tasks=None, role=ROLE):
        self.tasks = tasks or []
        self.role = role
        self.calls: list[tuple] = []

    def heartbeat(self, status="bereit", **kw):
        self.calls.append(("heartbeat", status))
        return {"paused": False}

    def rolle(self):
        return self.role

    def sitzungen_offen(self):
        return []

    def claim_tasks(self, limit=5, modus=None):
        self.calls.append(("claim", modus))
        return [t for t in self.tasks if modus is None or t.get("modus") == modus]

    def start_run(self, **kw):
        self.calls.append(("start_run", kw.get("modus"), kw.get("external_id")))
        return 7

    def schritte(self, run_id, steps):
        self.calls.append(("schritte", run_id, list(steps)))

    def report(self, **kw):
        self.calls.append(("report", kw.get("title"), kw.get("status")))
        self.struktur = kw.get("struktur")
        return {}

    def task_done(self, task_id, **kw):
        self.calls.append(("task_done", task_id, kw.get("result")))
        self.uebergaben = getattr(self, "uebergaben", []) + [kw.get("uebergabe", False)]

    def gelernt(self, text):
        self.calls.append(("gelernt", text))

    def spiegel(self, data):
        self.calls.append(("spiegel", sorted(data)))

    def artefakte(self, run_id, files):
        self.calls.append(("artefakte", run_id, [f["pfad"] for f in files]))
        return {}

    def ziele(self, data):
        self.calls.append(("ziele", data))

    def of(self, name):
        return [c for c in self.calls if c[0] == name]


class PiecesTest(unittest.TestCase):
    def test_role_block_and_subagents(self):
        block = rollen.role_block(ROLE)
        self.assertIn("Zander verbessern.", block)
        self.assertIn("Responsible for: Zander und Mi", block)
        self.assertEqual(rollen.role_block(None), "")
        merged = rollen.merge_subagents({"research": "alt"}, ROLE, lambda d, p, m: (d, p, m))
        self.assertEqual(merged["research"], "alt")
        self.assertEqual(merged["forschung"], ("Quellen lesen", "Lies Quellen.", "gpt-x"))
        # das SDK bekommt nur Modelle, die es kennt
        self.assertIsNone(engine._subagent("d", "p", "gpt-x").model)
        self.assertEqual(engine._subagent("d", "p", "haiku").model, "haiku")

    def test_step_recorder_batches_and_redacts(self):
        z = FakeZander()
        rec = rollen.StepRecorder(z, 7)
        rec(AssistantMessage([TextBlock("Ich lese STATE.md\nmehr")]))
        rec(AssistantMessage([ToolUseBlock("Read", {"file_path": "STATE.md"})]))
        rec(AssistantMessage([ToolUseBlock("Task", {"subagent_type": "forschung", "description": "Quellen",
                                                    "prompt": "nutze token=sk-abcdefghijkl1234"})]))
        rec.result("Fertig: drei Belege")
        steps = [s for c in z.of("schritte") for s in c[2]]
        self.assertEqual([s["art"] for s in steps], ["denken", "werkzeug", "unteragent", "ergebnis"])
        self.assertEqual(steps[1]["titel"], "Read STATE.md")
        self.assertEqual(steps[2]["rolle"], "forschung")
        self.assertNotIn("sk-abcdefghijkl1234", steps[2]["detail"])

    def test_step_recorder_parents_output_duration(self):
        z = FakeZander()
        uhr = iter([10.0, 10.5, 11.0, 11.25, 14.0])
        rec = rollen.StepRecorder(z, 7, clock=lambda: next(uhr))
        rec(AssistantMessage([ToolUseBlock("Task", {"subagent_type": "forschung", "description": "Quellen",
                                                    "prompt": "Finde Belege"}, id="tu_sub")]))          # 10.0
        rec(AssistantMessage([TextBlock("Ich suche")], parent_tool_use_id="tu_sub"))
        rec(AssistantMessage([ToolUseBlock("Read", {"file_path": "a.md"}, id="tu_a"),                   # 10.5
                              ToolUseBlock("Bash", {"command": "ls"}, id="tu_b")],                        # 11.0
                             parent_tool_use_id="tu_sub"))
        rec(UserMessage([ToolResultBlock("tu_a", "x" * 5000 + " token=sk-abcdefghijkl1234")],            # 11.25
                        parent_tool_use_id="tu_sub"))
        rec(UserMessage([ToolResultBlock("tu_unbekannt", "egal"), {"kaputt": True}]))
        rec(UserMessage("nur Text"))
        rec(UserMessage([ToolResultBlock("tu_sub", [{"type": "text", "text": "Drei Belege"},              # 14.0
                                                    {"type": "image"}], is_error=False)]))
        rec.result("Fertig")
        steps = [s for c in z.of("schritte") for s in c[2]]
        sub, denken, read, bash, read_aus, sub_aus, ergebnis = steps
        self.assertEqual((sub["art"], sub["tool_use_id"]), ("unteragent", "tu_sub"))
        self.assertNotIn("parent_tool_use_id", sub)
        self.assertEqual(denken["parent_tool_use_id"], "tu_sub")
        self.assertEqual((read["tool_use_id"], read["parent_tool_use_id"]), ("tu_a", "tu_sub"))
        self.assertEqual(bash["tool_use_id"], "tu_b")
        # Nachtrag: gekürzt, Geheimnis ersetzt, Dauer, Fehler
        self.assertEqual(read_aus["tool_use_id"], "tu_a")
        self.assertEqual(read_aus["dauer_ms"], 750)
        self.assertIs(read_aus["fehler"], False)
        self.assertLessEqual(len(read_aus["ausgabe"]), rollen.MAX_AUSGABE)
        self.assertTrue(read_aus["ausgabe"].endswith("…"))
        self.assertNotIn("art", read_aus)
        self.assertEqual(sub_aus, {"tool_use_id": "tu_sub", "ausgabe": "Drei Belege\n[image]", "dauer_ms": 4000,
                                   "fehler": False})
        self.assertEqual(ergebnis["art"], "ergebnis")
        self.assertEqual(rec.offen, {"tu_b": 11.0})       # Ergebnis fehlt: kein Nachtrag, kein Fehler
        rec2 = rollen.StepRecorder(z, 7, clock=lambda: 0.0)
        rec2.werkzeug("Bash", {"command": "x"}, tool_use_id="t1")
        rec2.ausgabe("t1", "Fehler: token=sk-abcdefghijkl1234", fehler=True)
        rec2.flush()
        nachtrag = z.of("schritte")[-1][2][-1]
        self.assertTrue(nachtrag["fehler"])
        self.assertNotIn("sk-abcdefghijkl1234", nachtrag["ausgabe"])

    def test_companies_from_zander_and_night_time(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            roles = [{"firma": "monsterumbau", "titel": "Monsterumbau", "aktiv": True, "auftrag": "Fachwerkhaus umbauen",
                      "zustaendig": ["Monsterumbau"], "nacht_um": "03:15"},
                     {"firma": "aus", "titel": "Aus", "aktiv": False}, {"firma": "../böse", "aktiv": True}]
            self.assertEqual(rollen.ensure_companies(roles, tmp, TEMPLATE_DIR), ["monsterumbau"])
            yaml_text = (tmp / "monsterumbau" / "company.yaml").read_text(encoding="utf-8")
            self.assertIn("name: Monsterumbau", yaml_text)
            self.assertIn("Fachwerkhaus umbauen", yaml_text)
            self.assertIn("mode: interesse", yaml_text)
            self.assertEqual(rollen.ensure_companies(roles, tmp, TEMPLATE_DIR), [])     # nur einmal
            self.assertEqual(rollen.night_time(roles, "monsterumbau"), "03:15")
            self.assertIsNone(rollen.night_time(roles, "aus"))
            at = scheduler._target_time(Settings(run_at="02:00"), 3, date(2026, 11, 28), "03:15")
            self.assertEqual((at.hour, at.minute), (3, 15))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class RoleRunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.company = self.tmp / "testprojekt"
        shutil.copytree(TEMPLATE_DIR, self.company)
        (self.company / "prompt_overrides" / "OVERRIDES.md").write_text("LOKALER OVERRIDE", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, zander, modus, *, reflection=None, limit=False, settings=None, zander_json=None):
        seen = []

        async def fake_query(prompt, options):
            seen.append({"prompt": prompt, "system": options.system_prompt, "agents": options.agents,
                         "max_turns": options.max_turns})
            import re
            m = re.search(r"journal/(\S+?)\.zander\.json", prompt)
            stem = m.group(1) if m else None
            if stem:   # der Agent schreibt seinen strukturierten Bericht und eine Datei
                (self.company / "workspace" / "SPEC.md").write_text("# Spec", encoding="utf-8")
                (self.company / "journal").mkdir(exist_ok=True)
                (self.company / "journal" / f"{stem}.zander.json").write_text(
                    zander_json or '{"artefakte": [{"pfad": "workspace/SPEC.md", "titel": "Spec"}, '
                    '{"pfad": "../../etc/passwd"}]}', encoding="utf-8")
            seen[-1]["model"] = options.model
            if limit:
                yield ResultMessage(result="Claude usage limit reached", is_error=True, api_error_status=429)
                return
            (self.company / "workspace" / "zwischenstand.md").write_text("# halb fertig", encoding="utf-8")
            yield AssistantMessage([ToolUseBlock("Read", {"file_path": "STATE.md"})])
            yield ResultMessage(result="Ergebnis: drei Belege gefunden", num_turns=4)

        async def fake_reflect(*a, **k):
            return reflection or {}

        settings = settings or Settings(claude_oauth_token="abo", model="claude-sonnet-5-5")
        with mock.patch.object(engine, "query", fake_query), \
                mock.patch.object(engine.selfopt, "reflect", fake_reflect), \
                mock.patch.object(engine.reporting, "send_morning_report", lambda *a, **k: None), \
                mock.patch.object(engine.ZanderClient, "from_env", lambda slug=None: zander):
            meta = asyncio.run(engine.run_night(self.company, settings, verbose=False, modus=modus))
        return meta, seen

    def test_on_demand_without_task_does_not_run(self):
        z = FakeZander(tasks=[{"id": 1, "directive": "nachts", "modus": "nacht"}])
        meta, seen = self._run(z, "auftrag")
        self.assertIn("skipped", meta)
        self.assertEqual(seen, [])

    def test_on_demand_run_follows_role_and_reports_back(self):
        z = FakeZander(tasks=[{"id": 5, "directive": "Belege für SPEC-03 finden", "modus": "sofort"}])
        meta, seen = self._run(z, "auftrag")
        self.assertEqual(meta["modus"], "auftrag")
        run = seen[0]
        self.assertTrue(run["prompt"].startswith("On-demand run"))
        self.assertIn("Belege für SPEC-03 finden", run["prompt"])
        self.assertIn("Zander verbessern.", run["system"])
        self.assertNotIn("LOKALER OVERRIDE", run["system"])          # die Rolle ersetzt lokale Overrides
        self.assertIn("forschung", run["agents"])
        self.assertLessEqual(run["max_turns"], engine.AUFTRAG_MAX_TURNS)
        self.assertEqual(z.of("start_run")[0][1], "auftrag")
        steps = [s for c in z.of("schritte") for s in c[2]]
        self.assertEqual([s["art"] for s in steps], ["werkzeug", "ergebnis"])
        self.assertEqual(z.of("task_done"), [("task_done", 5, "Ergebnis: drei Belege gefunden")])
        self.assertEqual(z.of("gelernt"), [])                         # Reflexion nur nachts
        self.assertTrue(z.of("spiegel"))
        self.assertEqual(z.of("artefakte"), [("artefakte", 7, ["workspace/SPEC.md", "workspace/zwischenstand.md"])])
        self.assertEqual(z.of("ziele"), [])
        self.assertNotIn("First paying customer", run["system"])

    def test_expired_template_and_current_local_goals(self):
        source = self.company / "goals.yaml"
        source.write_text("north_star: First paying customer\ngoals:\n"
                          "  - {metric: signups, target: 50, by: 2000-10-01}\n"
                          "  - {metric: revenue_usd, target: 100, by: 2000-11-01}\n", encoding="utf-8")
        z = FakeZander(tasks=[{"id": 5, "directive": "Stand prüfen", "modus": "sofort"}])
        _, seen = self._run(z, "auftrag")
        self.assertNotIn("First paying customer", seen[0]["system"])
        self.assertEqual(z.of("ziele"), [])
        source.write_text("north_star: Lernen\ngoals:\n"
                          "  - {metric: alt, target: 2, by: 2000-01-01}\n"
                          f"  - {{metric: notizen, target: 5, by: {date.today()}}}\n", encoding="utf-8")
        _, seen = self._run(z, "auftrag")
        self.assertNotIn("alt: NO DATA", seen[0]["system"])
        self.assertEqual(z.of("ziele")[0][1], {"nordstern": "Lernen", "ziele": [
            {"titel": "notizen", "messgroesse": "notizen", "zielwert": "5", "bis": str(date.today())}]})

    def test_own_question_is_closed_with_the_decision(self):
        """N1: Ein Auftrag mit art = "frage" endet mit der Entscheidung, die übrigen mit dem Bericht des Laufs."""
        z = FakeZander(tasks=[
            {"id": 5, "art": "frage", "directive": "Deine Frage zur eigenen Arbeit: Welche Quellen zuerst?",
             "modus": "sofort"},
            {"id": 6, "art": "auftrag", "directive": "Belege finden", "modus": "sofort"},
            {"id": 7, "art": "frage", "directive": "Deine Frage zur eigenen Arbeit: Wie benennen?",
             "modus": "sofort"}])
        _, seen = self._run(z, "auftrag", zander_json=json.dumps({
            "entscheidungen": {"5": "Erst Primärquellen, dann Übersichten.", "6": "gehört nicht dazu"},
            "fragen_an_alex": [{"text": "Darf ich das Abo kündigen?", "kategorie": "geld", "grund": "Vertrag"}]}))
        self.assertIn("YOUR OWN QUESTION", seen[0]["prompt"])
        self.assertIn('key \"5\"', seen[0]["prompt"])
        done = {c[1]: c[2] for c in z.of("task_done")}
        self.assertEqual(done[5], "Erst Primärquellen, dann Übersichten.")
        self.assertEqual(done[6], "Ergebnis: drei Belege gefunden")          # kein Spruch für Aufträge
        self.assertEqual(done[7], "Ergebnis: drei Belege gefunden")          # ohne Entscheidung: Bericht des Laufs
        # Frage mit Kategorie und Grund geht unverändert an Zander; die lokale Entscheidung bleibt hier
        self.assertEqual(z.struktur["fragen_an_alex"],
                         [{"text": "Darf ich das Abo kündigen?", "kategorie": "geld", "grund": "Vertrag"}])
        self.assertIn("entscheidungen", z.struktur)

    def test_goals_from_zander_reach_the_prompt(self):
        (self.company / "goals.yaml").write_text("north_star: Lokaler Nordstern\n", encoding="utf-8")
        role = {**ROLE, "ziele": [{"titel": "Fünf Vorschläge", "messgroesse": "vorschlaege", "zielwert": "5",
                                   "aktuell": 3, "fortschritt": 60, "zeitraum": "2027-01-15"}]}
        z = FakeZander(tasks=[{"id": 9, "directive": "x", "modus": "sofort"}], role=role)
        _, seen = self._run(z, "auftrag")
        self.assertIn("Fünf Vorschläge (KPI `vorschlaege`: 3 of 5) — 60 % · 2027-01-15", seen[0]["system"])
        self.assertNotIn("Lokaler Nordstern", seen[0]["system"])
        self.assertEqual(z.of("ziele"), [])                           # Ziele kommen schon aus Zander

        # das Journal blockiert den Nachtlauf nicht
        self.assertFalse((self.company / "journal" / f"{date.today().isoformat()}.md").exists())

    def test_zander_skills_replace_local_library(self):
        from nightshift import skills as skills_mod

        name = "tdd-" + "x" * 45
        text = "# Testgetrieben\n\nErst den Test, dann den Code.\n"
        root = self.company / ".skills"
        stale = root / "alt"
        stale.mkdir(parents=True)
        (stale / "SKILL.md").write_text("alt", encoding="utf-8")
        role = {**ROLE, "skills": [
            {"name": name, "beschreibung": "Tests zuerst.", "text": text},
            {"name": "../böse", "beschreibung": "ungültig", "text": "weg"},
            {"name": "x" * 65, "beschreibung": "zu lang", "text": "weg"},
        ]}
        z = FakeZander(tasks=[{"id": 10, "directive": "Code verbessern", "modus": "sofort"}], role=role)
        _, seen = self._run(z, "auftrag")

        skill_file = root / name / "SKILL.md"
        self.assertEqual(skill_file.read_text(encoding="utf-8"), text)
        self.assertFalse(stale.exists())
        self.assertEqual([p.name for p in root.iterdir()], [name])
        self.assertIn(f"- **{name}** — Tests zuerst.", seen[0]["system"])
        self.assertIn(f"→ Read: {skill_file}", seen[0]["system"])
        self.assertNotIn(str(skills_mod.SKILLS_DIR / "copywriting" / "SKILL.md"), seen[0]["system"])

    def test_local_skills_without_zander_or_role_skills(self):
        from nightshift import skills as skills_mod

        root = self.tmp / "lokale-skills"
        skill_file = root / "lokal" / "SKILL.md"
        skill_file.parent.mkdir(parents=True)
        skill_file.write_text("---\nname: lokal\ndescription: Lokale Anleitung.\n---\n# Lokal\n", encoding="utf-8")
        empty_role = FakeZander(tasks=[{"id": 11, "directive": "x", "modus": "sofort"}],
                                role={**ROLE, "skills": []})
        for z, modus in ((None, "nacht"), (empty_role, "auftrag")):
            with self.subTest(zander=z is not None), mock.patch.object(skills_mod, "SKILLS_DIR", root):
                _, seen = self._run(z, modus)
            self.assertIn("- **lokal** — Lokale Anleitung.", seen[0]["system"])
            self.assertIn(f"→ Read: {skill_file}", seen[0]["system"])

    def test_night_run_sends_learned_to_role(self):
        z = FakeZander()
        with mock.patch.object(engine.goals_mod, "is_review_day", return_value=False):
            meta, seen = self._run(z, "nacht", reflection={"grade": 7, "overrides_md": "- Kürzer berichten"})
        self.assertEqual(meta["modus"], "nacht")
        self.assertTrue(seen[0]["prompt"].startswith("Tonight's run"))
        self.assertEqual(seen[0]["max_turns"], 30)                    # aus der Rolle
        self.assertEqual(z.of("gelernt"), [("gelernt", "- Kürzer berichten")])
        self.assertTrue((self.company / "journal" / f"{date.today().isoformat()}.md").exists())

    def test_inactive_role_skips(self):
        z = FakeZander(role={**ROLE, "aktiv": False})
        meta, seen = self._run(z, "nacht")
        self.assertIn("inactive", meta["skipped"])


if __name__ == "__main__":
    unittest.main()


class HandoverTest(RoleRunTest):
    def test_limit_hands_task_over_instead_of_failing(self):
        z = FakeZander(tasks=[{"id": 5, "directive": "Belege", "modus": "sofort"}])
        with self.assertRaises(RuntimeError):
            self._run(z, "auftrag", limit=True)
        self.assertEqual(z.uebergaben, [True])
        self.assertIn("Lauf abgebrochen", z.of("task_done")[0][2])

    def test_restart_cancels_run_and_hands_over(self):
        """SIGTERM beim Deploy: der Lauf wird abgebrochen und übergibt seine Aufträge; er hat Herzschlag zugesagt."""
        z = FakeZander(tasks=[{"id": 6, "directive": "Neubau", "modus": "sofort"}])
        metas = []
        z.start_run = lambda **kw: metas.append(kw.get("meta")) or 7

        async def fake_query(prompt, options):
            await asyncio.sleep(30)
            yield None

        async def main():
            settings = Settings(claude_oauth_token="abo", model="claude-sonnet-5-5")
            with mock.patch.object(engine, "query", fake_query), \
                    mock.patch.object(engine.ZanderClient, "from_env", lambda slug=None: z):
                task = asyncio.create_task(engine.run_night(self.company, settings, verbose=False, modus="auftrag"))
                await asyncio.sleep(0.3)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        asyncio.run(main())
        self.assertEqual(metas[0]["lebt"], engine.LEBT_SEKUNDEN)
        self.assertEqual(z.uebergaben, [True])
        self.assertIn("neu gestartet", z.of("task_done")[0][2])

    def test_pause_cancels_run_and_hands_over(self):
        """Zanders paused im Herzschlag stoppt nur diesen Lauf und öffnet seinen Auftrag zur Übergabe."""
        z = FakeZander(tasks=[{"id": 7, "directive": "Neubau", "modus": "sofort"}])
        started = asyncio.Event()

        def heartbeat(status="bereit", **kw):
            z.calls.append(("heartbeat", status))
            return {"paused": bool(kw.get("run_id") and started.is_set())}

        z.heartbeat = heartbeat

        async def fake_query(prompt, options):
            started.set()
            await asyncio.sleep(30)
            yield None

        async def main():
            settings = Settings(claude_oauth_token="abo", model="claude-sonnet-5-5")
            with mock.patch.object(engine, "query", fake_query), \
                    mock.patch.object(engine, "LEBT_SEKUNDEN", 0.01), \
                    mock.patch.object(engine.ZanderClient, "from_env", lambda slug=None: z):
                return await asyncio.wait_for(
                    engine.run_night(self.company, settings, verbose=False, modus="auftrag"), timeout=2)

        meta = asyncio.run(main())
        self.assertIn("paused", meta["skipped"])
        self.assertEqual(z.uebergaben, [True])
        self.assertEqual([c[2] for c in z.of("report")], ["uebersprungen"])
        self.assertIn("angehalten", z.of("task_done")[0][2].lower())

    def test_abo_refuses_metered_roles_before_claim(self):
        for executor in ("openrouter", "kimi", "claude"):
            z = FakeZander(tasks=[{"id": 9, "directive": "test", "modus": "sofort"}],
                           role={**ROLE, "ausfuehrer": executor})
            meta, seen = self._run(z, "auftrag", settings=Settings(
                claude_oauth_token="" if executor == "claude" else "abo", anthropic_api_key="api",
                kimi_api_token="api", openrouter_api_key="api", openrouter_model="moonshotai/kimi"))
            self.assertIn("skipped", meta)
            self.assertEqual(seen, [])
            self.assertFalse(z.of("start_run") or z.of("claim_tasks"))

    def test_continuation_and_kimi_executor(self):
        from nightshift.zander_client import tasks_block
        block = tasks_block([{"id": 5, "directive": "Belege", "arbeitsstand": "## Plan\n- Quellen gelesen", "versuche": 1}])
        self.assertIn("CONTINUATION (attempt 2)", block)
        self.assertIn("    - Quellen gelesen", block)
        self.assertIn("stand_schreiben", block)
        z = FakeZander(tasks=[{"id": 5, "directive": "x", "modus": "sofort"}], role={**ROLE, "ausfuehrer": "kimi"})
        _, seen = self._run(z, "auftrag", settings=Settings(allow_paid_models=True, claude_oauth_token="abo", kimi_api_token="sk-kimi",
                                                            model="claude-sonnet-5-5"))
        self.assertEqual(seen[0]["model"], "kimi-k3.1-pro")
        z = FakeZander(tasks=[{"id": 6, "directive": "x", "modus": "sofort"}],
                       role={**ROLE, "ausfuehrer": "openrouter", "modell": "moonshotai/kimi-k3.1"})
        _, seen = self._run(z, "auftrag", settings=Settings(allow_paid_models=True, claude_oauth_token="abo", openrouter_api_key="sk-or-x",
                                                            model="claude-sonnet-5-5"))
        self.assertEqual(seen[0]["model"], "moonshotai/kimi-k3.1")


class CodeToolsTest(unittest.TestCase):
    def test_guardrails(self):
        import asyncio as aio
        from nightshift.tools import code_enabled
        from nightshift.tools.code_tools import _clean, build_code_tools
        settings = Settings(github_token="ghp_" + "x" * 30)
        role = {"werkzeuge": ["lesen", "code"], "repos": ["aelexxxx/Zander"]}
        self.assertTrue(code_enabled(settings, role))
        self.assertFalse(code_enabled(settings, {**role, "werkzeuge": ["lesen"]}))
        self.assertFalse(code_enabled(Settings(), role))
        tmp = Path(tempfile.mkdtemp())
        try:
            company = tmp / "zander-mi"
            shutil.copytree(TEMPLATE_DIR, company)
            from nightshift.config import load_company
            tools = {t.name: t for t in build_code_tools(settings, load_company(company), role, None)}
            push = tools["branch_pushen"].handler
            out = aio.run(push({"repo": "aelexxxx/Zander", "branch": "main"}))
            self.assertIn("agent/", out["content"][0]["text"])
            out = aio.run(push({"repo": "fremd/repo", "branch": "agent/x"}))
            self.assertIn("not allowed", out["content"][0]["text"])
            out = aio.run(tools["repo_klonen"].handler({"repo": "fremd/repo"}))
            self.assertIn("not allowed", out["content"][0]["text"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertEqual(_clean("push https://x-access-token:ghp_abc@github.com", "ghp_abc"),
                         "push https://x-access-token:***@github.com")

    def test_code_note_in_prompt(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            company = tmp / "zander-mi"
            shutil.copytree(TEMPLATE_DIR, company)
            seen = []

            async def fake_query(prompt, options):
                seen.append({"prompt": prompt, "env": dict(options.env)})
                yield ResultMessage(result="ok", num_turns=1)

            role = {**ROLE, "werkzeuge": ["lesen", "code"], "repos": ["aelexxxx/Zander"]}
            z = FakeZander(tasks=[{"id": 9, "directive": "Tippfehler", "modus": "sofort"}], role=role)
            settings = Settings(claude_oauth_token="abo", github_token="ghp_" + "x" * 30, model="claude-sonnet-5-5")
            with mock.patch.object(engine, "query", fake_query), \
                    mock.patch.object(engine.reporting, "send_morning_report", lambda *a, **k: None), \
                    mock.patch.dict(os.environ, {"GITHUB_TOKEN": "ghp_" + "x" * 30}), \
                    mock.patch.object(engine.ZanderClient, "from_env", lambda slug=None: z):
                asyncio.run(engine.run_night(company, settings, verbose=False, modus="auftrag"))
            self.assertIn("You can deliver code to these repos: aelexxxx/Zander", seen[0]["prompt"])
            self.assertNotIn("GITHUB_TOKEN", seen[0]["env"])          # kein Token in Bash
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
