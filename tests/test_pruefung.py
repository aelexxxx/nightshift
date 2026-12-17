"""Prüfung je Schritt (Zander ICM5, check.md): pass geht weiter, fail meldet die Prüfung und hält den Lauf an, ein
Zander, der `pruefung` nicht annimmt, stört nichts.

Run:  python -m unittest tests.test_pruefung
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from nightshift import engine, pruefung  # noqa: E402
from nightshift.config import TEMPLATE_DIR, Settings  # noqa: E402
from test_rollen import FakeZander, ResultMessage  # noqa: E402


def _context(titel: str, satz: str) -> str:
    """CONTEXT.md eines Schritts wie Zanders Arbeitskopie (programme/organisation/anbieter.py)."""
    return (f"# Schritt: {titel}\n\nAblauf „Nachtlauf“.\n\n## Eingaben\n\nDieser Lauf:\n- Gedächtnis\n\n"
            f"## Ausgabe\n\nBefunde.\n\nErgebnisse in `ausgabe/` ablegen.\n\n## Prüfung\n\n{satz}\n\n"
            "Ergebnis in `check.md`, erste Zeile `pass` oder `fail: <Grund>`.\n\n## Weiter\n\n- Nächster Schritt\n")


class PiecesTest(unittest.TestCase):
    def test_lines_like_zander(self):
        self.assertEqual(pruefung.zeile_lesen("PASS\nmehr"), "pass")
        self.assertEqual(pruefung.zeile_lesen("pass: gut"), "pass: gut")
        self.assertEqual(pruefung.zeile_lesen("Fail"), "fail: ohne Grund")
        self.assertEqual(pruefung.zeile_lesen("fail:  zu   kurz "), "fail: zu kurz")
        self.assertEqual(pruefung.zeile_lesen(""), "")
        self.assertEqual(pruefung.zeile_lesen("vielleicht"), "")
        self.assertEqual(pruefung.urteil_lesen("Ich prüfe.\n`fail: Zettel fehlen`"), "fail: Zettel fehlen")
        self.assertTrue(pruefung.urteil_lesen("Sieht gut aus").startswith("fail:"))

    def test_contract_from_context(self):
        d = Path(tempfile.mkdtemp()) / "01_gesundheit"
        d.mkdir()
        (d / "CONTEXT.md").write_text(_context("Gesundheit", "Jeder Befund nennt die betroffenen Zettel."), "utf-8")
        self.assertEqual(pruefung.vertrag(d), "Jeder Befund nennt die betroffenen Zettel.")
        (d / "CONTEXT.md").write_text(_context("Gesundheit", "Nicht festgelegt."), "utf-8")
        self.assertEqual(pruefung.vertrag(d), "")


class StepCheckRunTest(unittest.TestCase):
    """Ein Nachtlauf über einen ausgecheckten Ablauf mit zwei Schritten: der Agent legt die Ausgabe von Schritt 1 ab
    und will danach in Schritt 2 schreiben."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.company = self.tmp / "testprojekt"
        shutil.copytree(TEMPLATE_DIR, self.company)
        self.ablauf = self.company / "workspace" / "nachtlauf"
        for name, satz in (("01_gesundheit", "Jeder Befund nennt die betroffenen Zettel."),
                           ("02_staende", "Jede Seite stützt sich nur auf geltende Fakten.")):
            (self.ablauf / name / "ausgabe").mkdir(parents=True)
            (self.ablauf / name / "CONTEXT.md").write_text(_context(name, satz), encoding="utf-8")
            (self.ablauf / name / "check.md").write_text("", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _night(self, zander, verdicts):
        seen = {"judged": [], "step2": False}

        async def fake_query(prompt, options):
            if options.system_prompt == pruefung.SYSTEM:          # Urteil über den Weg der Engine
                seen["judged"].append(prompt)
                yield ResultMessage(result=verdicts.pop(0))
                return
            (self.ablauf / "01_gesundheit" / "ausgabe" / "befunde.md").write_text(
                "- Widerspruch in Zettel 12 und 40", encoding="utf-8")
            hook = options.hooks["PreToolUse"][0]
            self.assertEqual(hook.matcher, pruefung.SCHREIBEND)
            target = "workspace/nachtlauf/02_staende/ausgabe/stand.md"
            out = await hook.hooks[0]({"tool_name": "Write", "tool_input": {"file_path": target}}, "tu_2", None)
            if out.get("continue_") is False:
                seen["deny"] = out
                yield ResultMessage(result="Angehalten", num_turns=2)
                return
            (self.company / target).write_text("# Was jetzt gilt", encoding="utf-8")
            seen["step2"] = True
            yield ResultMessage(result="Fertig", num_turns=3)

        settings = Settings(claude_oauth_token="abo", model="claude-sonnet-5-5")
        with mock.patch.object(engine, "query", fake_query), \
                mock.patch.object(engine.selfopt, "reflect", lambda *a, **k: asyncio.sleep(0, {})), \
                mock.patch.object(engine.reporting, "send_morning_report", lambda *a, **k: None), \
                mock.patch.object(engine.ZanderClient, "from_env", lambda slug=None: zander):
            meta = asyncio.run(engine.run_night(self.company, settings, verbose=False, modus="nacht"))
        return meta, seen

    def _checks(self, zander):
        return [s for c in zander.of("schritte") for s in c[2] if "pruefung" in s]

    def _accepting(self, tasks=None):
        z = FakeZander(tasks=tasks)

        def schritte(run_id, steps):
            z.calls.append(("schritte", run_id, list(steps)))
            return True
        z.schritte = schritte
        return z

    def test_pass_goes_on_to_the_next_step(self):
        z = self._accepting(tasks=[{"id": 5, "directive": "Gedächtnis prüfen"}])
        meta, seen = self._night(z, ["pass", "pass: stützt sich auf Fakten"])
        self.assertTrue(seen["step2"])
        self.assertIn("Jeder Befund nennt die betroffenen Zettel.", seen["judged"][0])
        self.assertIn("Widerspruch in Zettel 12", seen["judged"][0])
        first = (self.ablauf / "01_gesundheit" / "check.md").read_text(encoding="utf-8")
        self.assertEqual(first.splitlines()[0], "pass")
        last = (self.ablauf / "02_staende" / "check.md").read_text(encoding="utf-8")   # endet mit dem Lauf
        self.assertEqual(last.splitlines()[0], "pass: stützt sich auf Fakten")
        checks = self._checks(z)
        self.assertEqual([c["pruefung"] for c in checks], ["pass", "pass: stützt sich auf Fakten"])
        self.assertEqual(checks[0]["tool_use_id"], "pruefung:workspace/nachtlauf/01_gesundheit")
        self.assertEqual([c[2] for c in z.of("report")], ["fertig"])
        self.assertEqual(z.uebergaben, [False])
        self.assertNotIn("angehalten", meta)

    def test_fail_reports_the_check_and_halts(self):
        z = self._accepting(tasks=[{"id": 5, "directive": "Gedächtnis prüfen"}])
        meta, seen = self._night(z, ["fail: Befund nennt keine Zettel-IDs"])
        self.assertFalse(seen["step2"])                                # der nächste Schritt startet nicht
        self.assertEqual(seen["deny"]["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertFalse((self.ablauf / "02_staende" / "ausgabe" / "stand.md").exists())
        first = (self.ablauf / "01_gesundheit" / "check.md").read_text(encoding="utf-8")
        self.assertEqual(first.splitlines()[0], "fail: Befund nennt keine Zettel-IDs")
        self.assertEqual([c["pruefung"] for c in self._checks(z)], ["fail: Befund nennt keine Zettel-IDs"])
        self.assertEqual(len(seen["judged"]), 1)                       # Schritt 2 wird nicht mehr geprüft
        self.assertEqual([c[2] for c in z.of("report")], ["uebersprungen"])
        self.assertEqual(z.uebergaben, [True])                         # der Auftrag wartet auf den nächsten Lauf
        self.assertIn("01_gesundheit", meta["angehalten"])

        # Nächster Lauf ohne neue Ausgabe: das fail bleibt stehen und hält wieder an, ohne neues Urteil
        befunde = self.ablauf / "01_gesundheit" / "ausgabe" / "befunde.md"
        stand = (self.ablauf / "01_gesundheit" / "check.md").stat().st_mtime
        os.utime(befunde, (stand - 10, stand - 10))
        gemeldet = []

        async def kein_urteil(prompt):
            raise AssertionError("kein neues Urteil erwartet")

        check = pruefung.Schrittpruefung(self.company, urteil=kein_urteil, melden=lambda *a: gemeldet.append(a) or 1)
        out = asyncio.run(check.vor_werkzeug(
            {"tool_input": {"file_path": str(self.ablauf / "02_staende" / "ausgabe" / "x.md")}}))
        self.assertFalse(out["continue_"])
        self.assertEqual([g[2] for g in gemeldet], ["fail: Befund nennt keine Zettel-IDs"])

        # Neue Ausgabe nach dem fail: neu geprüft
        os.utime(befunde, (stand + 10, stand + 10))
        check = pruefung.Schrittpruefung(self.company, urteil=lambda p: asyncio.sleep(0, "pass"),
                                         melden=lambda *a: True)
        out = asyncio.run(check.vor_werkzeug(
            {"tool_input": {"file_path": str(self.ablauf / "02_staende" / "ausgabe" / "x.md")}}))
        self.assertEqual(out, {})

        # Alex setzt nach der Antwort pass: Schritt 2 darf beginnen
        (self.ablauf / "01_gesundheit" / "check.md").write_text("pass: Alex ist einverstanden\n", encoding="utf-8")
        check = pruefung.Schrittpruefung(self.company, melden=lambda *a: True)
        out = asyncio.run(check.vor_werkzeug(
            {"tool_input": {"file_path": str(self.ablauf / "02_staende" / "ausgabe" / "x.md")}}))
        self.assertEqual(out, {})

    def test_old_zander_does_not_halt(self):
        """Nimmt Zander die Prüfung nicht an (alter Zander, Ablehnung, nicht erreichbar), läuft der Lauf wie bisher."""
        z = FakeZander(tasks=[{"id": 5, "directive": "Gedächtnis prüfen"}])   # schritte() -> None
        meta, seen = self._night(z, ["fail: Befund nennt keine Zettel-IDs", "pass"])
        self.assertTrue(seen["step2"])
        self.assertEqual([c[2] for c in z.of("report")], ["fertig"])
        self.assertEqual(z.uebergaben, [False])
        self.assertNotIn("angehalten", meta)

    def test_mechanical_checks_without_model(self):
        check = pruefung.Schrittpruefung(self.company)
        step = self.ablauf / "01_gesundheit"
        self.assertEqual(asyncio.run(check.pruefen(step)), "fail: Keine Ausgabe in ausgabe/.")
        (step / "ausgabe" / "a.md").write_text("x", encoding="utf-8")
        (step / "CONTEXT.md").write_text(_context("x", "Nicht festgelegt."), encoding="utf-8")
        self.assertTrue(asyncio.run(check.pruefen(step)).startswith("pass"))
        # außerhalb eines Schrittordners: nichts geschieht
        out = asyncio.run(check.vor_werkzeug({"tool_input": {"file_path": "STATE.md"}}))
        self.assertEqual(out, {})


if __name__ == "__main__":
    unittest.main()
