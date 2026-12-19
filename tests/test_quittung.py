"""Pflichtprüfung vor Außenwirkung (Zander FUND4): ein ausdrücklich gekennzeichneter Schritt übergibt einen geprüften
Entwurf an einen simulierten Versand. Verlorene Rückmeldung, falsche Fassung, verspätete Antwort, Neuversuch, Abbruch,
Rücknahme und doppelte Zustellung lösen keine doppelte oder vorzeitige Wirkung aus. Der gemeinsame Test mit dem echten
Zander liegt in Zander unter tests/test_fund4_gemeinsam.py.

Run:  python -m unittest tests.test_quittung
"""

from __future__ import annotations

import asyncio
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from nightshift import engine, pruefung, rollen, wirkung  # noqa: E402
from nightshift.config import TEMPLATE_DIR, Settings  # noqa: E402
from test_rollen import FakeZander, ResultMessage  # noqa: E402

AUSSENWIRKUNG = ("## Außenwirkung\n\nÜbergibt den geprüften Entwurf an den Versand.\n\nPflichtprüfung: Die Prüfung "
                 "geht mit `quittung` an Zander.\n\n")


def _context(titel: str, satz: str, *, aussen: bool = False) -> str:
    """CONTEXT.md wie Zanders Arbeitskopie (programme/organisation/anbieter.py), wahlweise mit „## Außenwirkung“."""
    return (f"# Schritt: {titel}\n\nAblauf „Versand“.\n\n## Eingaben\n\nDieser Lauf:\n- Entwurf\n\n"
            f"## Ausgabe\n\nEntwurf.\n\nErgebnisse in `ausgabe/` ablegen.\n\n## Prüfung\n\n{satz}\n\n"
            "Ergebnis in `check.md`, erste Zeile `pass` oder `fail: <Grund>`.\n\n"
            f"{AUSSENWIRKUNG if aussen else ''}## Weiter\n\n- Nächster Schritt\n")


class VertragsZander:
    """Zander nach dem Vertrag in docs/ENTWICKLUNG.md (Schritte-Weg mit Prüfung, Quittung), im Speicher.
    `verliere` schluckt so viele Antworten (die Meldung kommt an, die Antwort nicht)."""

    def __init__(self):
        self.quittungen: list[dict] = []
        self.laeufe: dict[int, str] = {}
        self.verliere = 0
        self.gesendet: list[dict] = []
        self.einloesungen: list[tuple] = []

    def quittung(self, run_id, step):
        self.gesendet.append(step)
        k = step["quittung"]
        q = self._quittieren(run_id, k, step["pruefung"])
        if self.verliere:
            self.verliere -= 1
            return None
        return dict(q)

    def _quittieren(self, run_id, k, zeile):
        gleich = next((q for q in self.quittungen if q["run_id"] == run_id and q["schritt"] == k["schritt"]
                       and q["versuch"] == k["versuch"]), None)
        if gleich is not None and (gleich["fassung"], gleich["pruefung"]) == (k["fassung"], zeile):
            return gleich                                                   # doppelte Zustellung
        if gleich is not None:                                              # Widerspruch im selben Versuch
            if gleich["zustand"] == "bestaetigt":
                gleich["zustand"] = "abgelehnt"
            return {"id": None, "run_id": run_id, **k, "pruefung": zeile, "zustand": "abgelehnt",
                    "grund": "Widersprüchliche Meldung"}
        gleiche = [q for q in self.quittungen if q["run_id"] == run_id and q["schritt"] == k["schritt"]]
        gesperrt = [q for q in self.quittungen if q["schritt"] == k["schritt"] and q["fassung"] == k["fassung"]
                    and (q["zustand"] == "zurueckgenommen" or q.get("eingeloest"))]
        if gleiche and k["versuch"] < max(q["versuch"] for q in gleiche):
            zustand = "veraltet"
        elif not zeile.startswith("pass") or self.laeufe.get(run_id, "laeuft") not in ("laeuft", "wartet") or gesperrt:
            zustand = "abgelehnt"
        else:
            zustand = "bestaetigt"
        if zustand != "veraltet":
            for q in gleiche:
                if q["zustand"] == "bestaetigt":
                    q["zustand"] = "veraltet"
        q = {"id": len(self.quittungen) + 1, "run_id": run_id, **k, "pruefung": zeile, "zustand": zustand,
             "grund": ""}
        self.quittungen.append(q)
        return q

    def quittung_einloesen(self, run_id, quittung_id, kennung):
        self.einloesungen.append((run_id, quittung_id))
        q = next((q for q in self.quittungen if q["id"] == quittung_id and q["run_id"] == run_id), None)
        if q is None or any(q[x] != kennung[x] for x in ("schritt", "versuch", "fassung")):
            return {"eingeloest": False, "grund": "Kennung passt nicht"}
        if self.laeufe.get(run_id, "laeuft") != "laeuft":
            return {"eingeloest": False, "grund": "Lauf nicht aktiv", "quittung": dict(q)}
        if q["zustand"] == "eingeloest":
            return {"eingeloest": True, "erneut": True, "quittung": dict(q)}
        if q["zustand"] != "bestaetigt":
            return {"eingeloest": False, "grund": f"Quittung {q['zustand']}"}
        if any(o is not q and o["schritt"] == q["schritt"] and o["fassung"] == q["fassung"]
               and (o["zustand"] == "zurueckgenommen" or o.get("eingeloest")) for o in self.quittungen):
            return {"eingeloest": False, "grund": "Fassung gesperrt oder schon eingelöst"}
        q["zustand"], q["eingeloest"] = "eingeloest", True
        return {"eingeloest": True, "erneut": False, "quittung": dict(q)}

    def zuruecknehmen(self, quittung_id):
        """Wie Zander: sperrt die Fassung für den Agenten, auch bestätigte Quittungen anderer Läufe."""
        ref = self.quittungen[quittung_id - 1]
        for q in self.quittungen:
            if q is ref or (q["schritt"] == ref["schritt"] and q["fassung"] == ref["fassung"]
                            and q["zustand"] in ("bestaetigt", "eingeloest")):
                q["zustand"] = "zurueckgenommen"


class _Fall(unittest.TestCase):
    """Ablauf mit zwei Schritten: 01_entwurf ist als Außenwirkung gekennzeichnet (Versand), 02_ablage nicht."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "firma"
        self.ablauf = self.root / "workspace" / "versand"
        for name, aussen in (("01_entwurf", True), ("02_ablage", False)):
            (self.ablauf / name / "ausgabe").mkdir(parents=True)
            (self.ablauf / name / "CONTEXT.md").write_text(
                _context(name, "Der Entwurf nennt Empfänger und Betreff.", aussen=aussen), encoding="utf-8")
            (self.ablauf / name / "check.md").write_text("", encoding="utf-8")
        self.schritt = self.ablauf / "01_entwurf"
        self.entwurf = self.schritt / "ausgabe" / "entwurf.md"
        self.entwurf.write_text("An: Kundin\nBetreff: Angebot\n\nGuten Tag", encoding="utf-8")
        self.ausgang = self.tmp / "ausgang"
        self.zander = VertragsZander()
        self.urteile = 0

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _waechter(self, run_id, *, urteil="pass"):
        recorder = rollen.StepRecorder(self.zander, run_id)
        recorder.flush = lambda: None

        async def urteilen(prompt):
            self.urteile += 1
            return urteil

        return pruefung.Schrittpruefung(self.root, urteil=urteilen, melden=lambda *a: True,
                                        quittieren=recorder.quittung, run_id=run_id)

    def _weiter(self, waechter) -> dict:
        """Der Agent will in den Folgeschritt schreiben."""
        return asyncio.run(waechter.vor_werkzeug(
            {"tool_input": {"file_path": str(self.ablauf / "02_ablage" / "ausgabe" / "x.md")}}))

    def _senden(self, run_id, *, freigegeben=True) -> dict:
        return wirkung.ausfuehren(self.zander, self.schritt, run_id=run_id, freigegeben=freigegeben,
                                  ausgang=self.ausgang)

    def _gesendet(self) -> int:
        return len(list(self.ausgang.glob("*.json"))) if self.ausgang.exists() else 0

class PflichtTest(_Fall):
    def test_nur_gekennzeichnete_schritte_sind_pflicht(self):
        self.assertIn("Versand", pruefung.pflicht(self.schritt))
        self.assertEqual(pruefung.pflicht(self.ablauf / "02_ablage"), "")
        self.assertEqual(pruefung.vertrag(self.schritt), "Der Entwurf nennt Empfänger und Betreff.")
        res = wirkung.ausfuehren(self.zander, self.ablauf / "02_ablage", run_id=1, freigegeben=True,
                                 ausgang=self.ausgang)
        self.assertFalse(res["ausgefuehrt"])

    def test_pflicht_braucht_auch_nach_einem_pass_ein_pruefkriterium(self):
        self.assertEqual(self._weiter(self._waechter(1)), {})
        (self.schritt / "CONTEXT.md").write_text(_context("x", "Nicht festgelegt.", aussen=True), encoding="utf-8")
        self.assertFalse(self._senden(1)["ausgefuehrt"])
        self.assertFalse(self._weiter(self._waechter(1))["continue_"])
        self.assertIn("Prüfkriterium", self.zander.gesendet[-1]["pruefung"])
        self.assertEqual(self._gesendet(), 0)

    def test_manuelles_pass_ersetzt_keine_pflichtpruefung(self):
        self.assertFalse(self._weiter(self._waechter(1, urteil="fail: fehlt"))["continue_"])
        (self.schritt / "check.md").write_text("pass", encoding="utf-8")
        self.assertFalse(self._weiter(self._waechter(1, urteil="fail: fehlt"))["continue_"])
        self.assertFalse(self._senden(1)["ausgefuehrt"])
        self.assertEqual(self.urteile, 2)

    def test_passende_quittung_und_freigabe_erlauben_genau_einen_versand(self):
        w = self._waechter(1)
        self.assertEqual(self._weiter(w), {})
        stand = pruefung.stand_lesen(self.schritt)
        self.assertEqual(stand["anfrage"], {"schritt": "workspace/versand/01_entwurf", "versuch": 1,
                                            "fassung": pruefung.fassung(self.schritt)})
        self.assertEqual(stand["quittung"]["zustand"], "bestaetigt")
        self.assertEqual(self.zander.gesendet[0]["tool_use_id"], "pruefung:workspace/versand/01_entwurf")
        self.assertFalse(self._senden(1, freigegeben=False)["ausgefuehrt"])     # Quittung ist keine Freigabe
        self.assertEqual(self._gesendet(), 0)
        self.assertTrue(self._senden(1)["ausgefuehrt"])
        again = self._senden(1)                                                  # doppelte Zustellung
        self.assertFalse(again["ausgefuehrt"])
        self.assertIn("schon ausgeführt", again["grund"])
        self.assertEqual(self._gesendet(), 1)
        self.assertEqual(len(self.zander.einloesungen), 1)

    def test_verlorene_rueckmeldung_haelt_an_und_liefert_mit_derselben_kennung_nach(self):
        self.zander.verliere = 2                                                 # beide Zustellungen ohne Antwort
        w = self._waechter(1)
        out = self._weiter(w)
        self.assertFalse(out["continue_"])                                       # Folgeschritt angehalten
        self.assertIn("Keine Quittung", w.halt)
        stand = pruefung.stand_lesen(self.schritt)
        self.assertIn("derselben Kennung", stand["wartet"])
        self.assertFalse(self._senden(1)["ausgefuehrt"])
        self.assertEqual(self._gesendet(), 0)
        self.assertEqual(len(self.zander.quittungen), 1)                         # zweimal gesendet, einmal quittiert

        # Wiederaufnahme im selben Lauf: dieselbe Kennung, kein neues Urteil, keine zweite Quittung
        urteile = self.urteile
        w = self._waechter(1)
        self.assertEqual(self._weiter(w), {})
        self.assertEqual(self.urteile, urteile)
        self.assertEqual({tuple(s["quittung"].values()) for s in self.zander.gesendet},
                         {("workspace/versand/01_entwurf", 1, pruefung.fassung(self.schritt))})
        self.assertEqual(len(self.zander.quittungen), 1)
        self.assertEqual(pruefung.stand_lesen(self.schritt)["wartet"], "")
        self.assertTrue(self._senden(1)["ausgefuehrt"])
        self.assertEqual(self._gesendet(), 1)

    def test_falsche_fassung_wird_neu_geprueft_und_nicht_gesendet(self):
        self.assertEqual(self._weiter(self._waechter(1)), {})
        self.entwurf.write_text("An: Kundin\nBetreff: Angebot\n\nGeänderter Text", encoding="utf-8")
        res = self._senden(1)
        self.assertFalse(res["ausgefuehrt"])
        self.assertIn("quittierte Fassung", res["grund"])
        self.assertEqual(self.zander.einloesungen, [])
        # Der Wächter prüft die neue Fassung als Versuch 2, die alte Quittung wird veraltet
        self.assertEqual(self._weiter(self._waechter(1)), {})
        stand = pruefung.stand_lesen(self.schritt)
        self.assertEqual(stand["anfrage"]["versuch"], 2)
        self.assertEqual([q["zustand"] for q in self.zander.quittungen], ["veraltet", "bestaetigt"])
        self.assertTrue(self._senden(1)["ausgefuehrt"])
        self.assertEqual(self._gesendet(), 1)

    def test_verspaetete_antwort_eines_alten_versuchs_gilt_nicht(self):
        self.assertEqual(self._weiter(self._waechter(1)), {})
        alt = dict(pruefung.stand_lesen(self.schritt)["quittung"])
        self.entwurf.write_text("Neue Fassung", encoding="utf-8")
        self.zander.verliere = 2
        self.assertFalse(self._weiter(self._waechter(1))["continue_"])           # Versuch 2 ohne Antwort
        stand = pruefung.stand_lesen(self.schritt)
        stand["quittung"] = alt                                                  # späte Antwort für Versuch 1
        pruefung.stand_schreiben(self.schritt, stand)
        self.assertFalse(self._senden(1)["ausgefuehrt"])
        self.assertEqual(self._gesendet(), 0)

    def test_fail_haelt_an_ohne_versand(self):
        w = self._waechter(1, urteil="fail: Empfänger fehlt")
        self.assertFalse(self._weiter(w)["continue_"])
        self.assertIn("abgelehnt", w.halt)
        self.assertFalse(self._senden(1)["ausgefuehrt"])
        self.assertEqual(self.zander.einloesungen, [])

    def test_abbruch_und_ruecknahme_lassen_den_versand_gesperrt(self):
        self.assertEqual(self._weiter(self._waechter(1)), {})
        self.zander.laeufe[1] = "fehler"                                         # Lauf abgebrochen
        self.assertFalse(self._senden(1)["ausgefuehrt"])
        self.assertEqual(self._gesendet(), 0)

        self.zander.laeufe[2] = "laeuft"                                         # neuer Lauf, Alex nimmt zurück
        self.assertEqual(self._weiter(self._waechter(2)), {})
        self.zander.zuruecknehmen(pruefung.stand_lesen(self.schritt)["quittung"]["id"])
        res = self._senden(2)
        self.assertFalse(res["ausgefuehrt"])
        self.assertIn("zurueckgenommen", res["grund"])
        self.assertEqual(self._gesendet(), 0)

    def test_neustart_beginnt_mit_versuch_eins_und_sendet_nicht_doppelt(self):
        self.assertEqual(self._weiter(self._waechter(1)), {})
        self.assertTrue(self._senden(1)["ausgefuehrt"])
        # Neustart als neuer Lauf mit derselben Fassung: neue Kennung, aber kein zweiter Versand
        w = self._waechter(2)
        self._weiter(w)
        stand = pruefung.stand_lesen(self.schritt)
        self.assertEqual((stand["run_id"], stand["anfrage"]["versuch"]), (2, 1))
        self.assertFalse(self._senden(2)["ausgefuehrt"])
        self.assertEqual(self._gesendet(), 1)

    def test_einloesen_ohne_lokalen_versand_wird_nachgeholt(self):
        """Absturz zwischen Einlösen und Versand: dieselbe Quittung meldet `erneut`, der Ausgang kennt die Fassung
        nicht, der Versand geschieht genau einmal."""
        self.assertEqual(self._weiter(self._waechter(1)), {})
        stand = pruefung.stand_lesen(self.schritt)
        self.zander.quittung_einloesen(1, stand["quittung"]["id"], stand["anfrage"])
        res = self._senden(1)
        self.assertTrue(res["ausgefuehrt"] and res["erneut"])
        self.assertFalse(self._senden(1)["ausgefuehrt"])
        self.assertEqual(self._gesendet(), 1)


class StrengTest(_Fall):
    """Korrekturen nach der Integration: keine alte lokale Quittung als neue Antwort, fehlgeformte Antworten,
    Ausfall, ausdrückliche Freigabe, laufübergreifende Rücknahme, Widerspruch im selben Versuch."""

    def test_alte_lokale_quittung_gilt_nicht_als_neue_antwort(self):
        self.assertEqual(self._weiter(self._waechter(1)), {})                   # bestätigt und lokal abgelegt
        self.assertEqual(pruefung.stand_lesen(self.schritt)["quittung"]["zustand"], "bestaetigt")
        self.zander.verliere = 99                                                # Zander antwortet nicht mehr
        w = self._waechter(1)
        self.assertFalse(self._weiter(w)["continue_"])
        self.assertIn("Keine Quittung", w.halt)
        self.assertIsNone(pruefung.stand_lesen(self.schritt)["quittung"])
        self.assertFalse(self._senden(1)["ausgefuehrt"])
        self.assertEqual(self.zander.einloesungen, [])

    def test_fehlgeformte_antwort_oder_ausfall_beim_einloesen_sendet_nicht(self):
        self.assertEqual(self._weiter(self._waechter(1)), {})
        stand = pruefung.stand_lesen(self.schritt)
        echt = dict(stand["quittung"], zustand="eingeloest")
        for antwort in (None, "ok", {"eingeloest": "ja", "quittung": echt}, {"eingeloest": True},
                        {"eingeloest": True, "quittung": {**echt, "pruefung": "passiert"}},
                        {"eingeloest": True, "quittung": {**echt, "versuch": True}},
                        {"eingeloest": True, "quittung": {**echt, "id": 99}},
                        {"eingeloest": True, "quittung": {**echt, "run_id": 2}},
                        {"eingeloest": True, "quittung": {**echt, "fassung": "0" * 64}},
                        {"eingeloest": True, "quittung": {**echt, "zustand": "bestaetigt"}}):
            with mock.patch.object(self.zander, "quittung_einloesen", lambda *a, _r=antwort: _r):
                self.assertFalse(self._senden(1)["ausgefuehrt"], antwort)

        def ausfall(*a):
            raise TimeoutError("weg")
        with mock.patch.object(self.zander, "quittung_einloesen", ausfall):
            res = self._senden(1)
        self.assertFalse(res["ausgefuehrt"])
        self.assertIn("TimeoutError", res["grund"])
        for freigabe in ("ja", 1, None):                                       # nur ausdrücklich True
            self.assertFalse(wirkung.ausfuehren(self.zander, self.schritt, run_id=1, freigegeben=freigabe,
                                                ausgang=self.ausgang)["ausgefuehrt"])
        self.assertEqual(self._gesendet(), 0)
        self.assertTrue(self._senden(1)["ausgefuehrt"])
        self.assertEqual(self._gesendet(), 1)

    def test_fassung_aendert_sich_waehrend_des_einloesens(self):
        self.assertEqual(self._weiter(self._waechter(1)), {})
        echt = self.zander.quittung_einloesen

        def einloesen_und_aendern(*a):
            res = echt(*a)
            self.entwurf.write_text("Untergeschoben", encoding="utf-8")
            return res
        with mock.patch.object(self.zander, "quittung_einloesen", einloesen_und_aendern):
            res = self._senden(1)
        self.assertFalse(res["ausgefuehrt"])
        self.assertIn("geändert", res["grund"])
        self.assertEqual(self._gesendet(), 0)

    def test_ruecknahme_in_einem_lauf_sperrt_die_bestaetigung_eines_anderen(self):
        self.zander.laeufe.update({1: "laeuft", 2: "laeuft"})
        self.assertEqual(self._weiter(self._waechter(1)), {})                   # Lauf 1 bestätigt
        lauf1 = pruefung.stand_lesen(self.schritt)
        self.assertEqual(self._weiter(self._waechter(2)), {})                   # Lauf 2 bestätigt dieselbe Fassung
        self.zander.zuruecknehmen(pruefung.stand_lesen(self.schritt)["quittung"]["id"])   # Rücknahme in Lauf 2
        pruefung.stand_schreiben(self.schritt, lauf1)                            # Lauf 1 hält noch seine Quittung
        res = self._senden(1)
        self.assertFalse(res["ausgefuehrt"])
        self.assertEqual(self._gesendet(), 0)

    def test_erneutes_einloesen_nach_abbruch_sendet_nicht(self):
        self.assertEqual(self._weiter(self._waechter(1)), {})
        stand = pruefung.stand_lesen(self.schritt)
        self.zander.quittung_einloesen(1, stand["quittung"]["id"], stand["anfrage"])   # eingelöst, dann Absturz
        self.zander.laeufe[1] = "fehler"                                         # und Abbruch
        res = self._senden(1)
        self.assertFalse(res["ausgefuehrt"])
        self.assertIn("nicht aktiv", res["grund"])
        self.assertEqual(self._gesendet(), 0)

    def test_widerspruch_im_selben_versuch_ergibt_keine_gueltige_quittung(self):
        self.assertEqual(self._weiter(self._waechter(1)), {})
        stand = pruefung.stand_lesen(self.schritt)
        recorder = rollen.StepRecorder(self.zander, 1)
        recorder.flush = lambda: None
        anders = recorder.quittung("x", "", "pass", "pruefung:x", {**stand["anfrage"], "fassung": "0" * 64})
        self.assertEqual((anders["id"], anders["zustand"]), (None, "abgelehnt"))
        self.assertFalse(pruefung.quittung_passt(anders, 1, {**stand["anfrage"], "fassung": "0" * 64}, "pass"))
        self.assertEqual(self.zander.quittungen[0]["zustand"], "abgelehnt")     # auch die alte gilt nicht mehr
        self.assertFalse(self._senden(1)["ausgefuehrt"])


class ClientTest(unittest.TestCase):
    def test_quittung_nur_fuer_die_eigene_kennung_ohne_rueckfall(self):
        from nightshift.zander_client import ZanderClient
        c = ZanderClient(url="http://zander.test", token="t", agent="nightshift/firma")
        k = {"schritt": "workspace/versand/01_entwurf", "versuch": 2, "fassung": "a" * 64}
        step = {"art": "ergebnis", "pruefung": "pass", "quittung": k}
        posts = []
        antworten = [{"gespeichert": 1, "quittungen": [{**k, "versuch": 1, "zustand": "bestaetigt"},
                                                       {**k, "zustand": "bestaetigt", "id": 4}]},
                     {"gespeichert": 1},                                  # alter Zander ohne Quittung
                     None,                                                # nicht erreichbar
                     {"eingeloest": True}]
        with mock.patch.object(ZanderClient, "_post", lambda self, path, body: posts.append((path, body))
                               or antworten.pop(0)):
            self.assertEqual(c.quittung(7, step)["id"], 4)
            self.assertIsNone(c.quittung(7, step))
            self.assertIsNone(c.quittung(7, step))
            self.assertIsNone(c.quittung(None, step))
            c.quittung_einloesen(7, 4, {**k, "extra": 1})
        self.assertEqual([p for p, _ in posts], ["/api/agents/runs/7/schritte"] * 3
                         + ["/api/agents/runs/7/quittungen/4/einloesen"])
        self.assertTrue(all(b["schritte"] == [step] for _, b in posts[:3]))       # kein zweiter Versuch ohne Feld
        self.assertEqual(posts[3][1], k)


class EngineTest(unittest.TestCase):
    """Ein Nachtlauf über den Ablauf: ohne Quittung startet der Folgeschritt nicht, mit Quittung schon."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.company = self.tmp / "testprojekt"
        shutil.copytree(TEMPLATE_DIR, self.company)
        self.ablauf = self.company / "workspace" / "versand"
        for name, aussen in (("01_entwurf", True), ("02_ablage", False)):
            (self.ablauf / name / "ausgabe").mkdir(parents=True)
            (self.ablauf / name / "CONTEXT.md").write_text(_context(name, "Der Entwurf nennt Empfänger.", aussen=aussen),
                                                           encoding="utf-8")
            (self.ablauf / name / "check.md").write_text("", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _night(self, zander):
        seen = {"step2": False}

        async def fake_query(prompt, options):
            if options.system_prompt == pruefung.SYSTEM:
                yield ResultMessage(result="pass")
                return
            (self.ablauf / "01_entwurf" / "ausgabe" / "entwurf.md").write_text("An: Kundin", encoding="utf-8")
            hook = options.hooks["PreToolUse"][0]
            out = await hook.hooks[0]({"tool_name": "Write", "tool_input": {
                "file_path": "workspace/versand/02_ablage/ausgabe/x.md"}}, "tu_2", None)
            if out.get("continue_") is False:
                yield ResultMessage(result="Angehalten", num_turns=2)
                return
            seen["step2"] = True
            yield ResultMessage(result="Fertig", num_turns=3)

        settings = Settings(claude_oauth_token="abo", model="claude-sonnet-5-5")
        with mock.patch.object(engine, "query", fake_query), \
                mock.patch.object(engine.selfopt, "reflect", lambda *a, **k: asyncio.sleep(0, {})), \
                mock.patch.object(engine.reporting, "send_morning_report", lambda *a, **k: None), \
                mock.patch.object(engine.ZanderClient, "from_env", lambda slug=None: zander):
            meta = asyncio.run(engine.run_night(self.company, settings, verbose=False, modus="nacht"))
        return meta, seen

    def _zander(self, vertrag):
        z = FakeZander(tasks=[{"id": 5, "directive": "Entwurf übergeben"}])
        z.quittung = vertrag.quittung
        z.quittung_einloesen = vertrag.quittung_einloesen
        return z

    def test_ohne_quittung_wartet_der_lauf(self):
        vertrag = VertragsZander()
        vertrag.verliere = 99
        meta, seen = self._night(self._zander(vertrag))
        self.assertFalse(seen["step2"])
        self.assertIn("Pflichtprüfung", meta["angehalten"])
        stand = pruefung.stand_lesen(self.ablauf / "01_entwurf")
        self.assertEqual((stand["run_id"], stand["anfrage"]["versuch"]), (7, 1))   # FakeZander.start_run -> 7

    def test_mit_quittung_geht_es_weiter(self):
        vertrag = VertragsZander()
        meta, seen = self._night(self._zander(vertrag))
        self.assertTrue(seen["step2"])
        self.assertNotIn("angehalten", meta)
        self.assertEqual([q["zustand"] for q in vertrag.quittungen], ["bestaetigt"])


class UnterbrechungTest(_Fall):
    def test_geaendertes_kriterium_braucht_neues_urteil(self):
        w = self._waechter(1)

        async def ungueltig(prompt):
            (self.schritt / "CONTEXT.md").write_text(_context("x", "Neue Prüfung.", aussen=True), encoding="utf-8")
            return "pass"

        w.urteil = ungueltig
        self.assertFalse(self._weiter(w)["continue_"])
        self.assertEqual(self.zander.gesendet, [])
        self.assertFalse(self._senden(1)["ausgefuehrt"])
        self.assertFalse(self._weiter(self._waechter(1, urteil="fail: neue Prüfung"))["continue_"])

    def test_leeres_kriterium_uebernimmt_keine_anleitung(self):
        (self.schritt / "CONTEXT.md").write_text(_context("x", "   ", aussen=True), encoding="utf-8")
        self.assertFalse(self._weiter(self._waechter(1))["continue_"])
        self.assertEqual(self.urteile, 0)
        self.assertEqual(self._gesendet(), 0)

    def test_schreibabbruch_hinterlaesst_keine_sendung(self):
        self.assertEqual(self._weiter(self._waechter(1)), {})
        with mock.patch.object(wirkung.json, "dump", side_effect=OSError("Schreibabbruch")):
            with self.assertRaises(OSError):
                self._senden(1)
        self.assertEqual(list(self.ausgang.iterdir()), [])
        self.assertTrue(self._senden(1)["ausgefuehrt"])
        self.assertEqual(self._gesendet(), 1)


if __name__ == "__main__":
    unittest.main()
