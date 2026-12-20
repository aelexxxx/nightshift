"""Außenwirkung nach Pflichtprüfung (Zander FUND4): höchstens eine Wirkung je Schritt und Fassung.

`ausfuehren` startet die Wirkung eines als „## Außenwirkung“ gekennzeichneten Schritts nur, wenn

1. die Quittung im Wartezustand (`quittung.json`) Lauf, Schritt, Versuch und Fassung mit `pass` bestätigt,
2. die Ausgabe noch genau die quittierte Fassung ist,
3. die Freigabe vorliegt (getrennt von der Quittung: die Quittung bestätigt die Prüfung, nicht die Erlaubnis),
4. der Ausgang diese Fassung noch nicht kennt und
5. Zander die Quittung unmittelbar davor einlöst (genau einmal; ein zweites Einlösen derselben Quittung meldet
   `erneut`, dann entscheidet der Ausgang über eine Wiederholung).

Die einzige Wirkung hier ist die lokale Attrappe `versand_simulieren`: Sie legt eine Datei im Ausgang ab, es geht
nichts nach außen.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime
from pathlib import Path

from . import pruefung


def _datei(ausgang: Path, schluessel: str) -> Path:
    return Path(ausgang) / f"{hashlib.sha256(schluessel.encode('utf-8')).hexdigest()[:32]}.json"


def versand_simulieren(ausgang: Path, schluessel: str, schritt: Path) -> bool:
    """Attrappe eines Versands: legt die Sendung exklusiv im Ausgang ab. -> neu abgelegt? (False: schon vorhanden)"""
    Path(ausgang).mkdir(parents=True, exist_ok=True)
    root = schritt / pruefung.AUSGABE
    sendung = {"schluessel": schluessel, "am": f"{datetime.now():%Y-%m-%d %H:%M:%S}",
               "dateien": [p.relative_to(root).as_posix() for p in pruefung._ausgabe_dateien(schritt)]}
    # Erst die vollständig geschriebene Datei exklusiv sichtbar machen.
    with tempfile.NamedTemporaryFile(dir=ausgang, mode="w", encoding="utf-8") as f:
        json.dump(sendung, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
        try:
            os.link(f.name, _datei(ausgang, schluessel))
        except FileExistsError:
            return False
    return True


def _eingeloest(res, quittung: dict, kennung: dict, run_id) -> str:
    """Prüft Zanders Antwort auf das Einlösen. -> leer, wenn sie genau diese Quittung als eingelöst bestätigt, sonst
    der Grund (auch bei fehlgeformter Antwort)."""
    if not isinstance(res, dict):
        return "keine oder keine lesbare Antwort"
    if res.get("eingeloest") is not True:
        return str(res.get("grund") or "nicht eingelöst")
    q = res.get("quittung")
    if not isinstance(q, dict):
        return "Antwort ohne Quittung"
    if q.get("id") != quittung.get("id") or q.get("run_id") != run_id:
        return "Antwort nennt eine andere Quittung oder einen anderen Lauf"
    if any(q.get(k) != kennung.get(k) for k in ("schritt", "versuch", "fassung")):
        return "Antwort nennt eine andere Kennung"
    if q.get("zustand") != "eingeloest" or not pruefung.quittung_passt(q, run_id, kennung, quittung["pruefung"]):
        return f"Quittung ist {q.get('zustand')}"
    return ""


def ausfuehren(zander, schritt: Path, *, run_id, freigegeben: bool, ausgang: Path, wirkung=versand_simulieren) -> dict:
    """Wirkung eines Pflichtschritts höchstens einmal. -> {ausgefuehrt, grund} (grund erklärt jede Absage).
    `freigegeben` muss ausdrücklich True sein; jede andere Angabe gilt als fehlende Freigabe."""
    schritt = Path(schritt)

    def nein(grund: str) -> dict:
        return {"ausgefuehrt": False, "grund": grund}

    if not pruefung.pflicht(schritt):
        return nein("Der Schritt ist nicht als Außenwirkung gekennzeichnet.")
    stand = pruefung.stand_lesen(schritt)
    kennung, quittung = stand.get("anfrage") or {}, stand.get("quittung") or {}
    zeile = str(stand.get("zeile") or "")
    if not pruefung.quittung_passt(quittung, run_id, kennung, zeile):
        return nein(stand.get("wartet") or "Keine bestätigte Quittung für diesen Lauf, Versuch und diese Fassung.")
    if not pruefung.vertrag(schritt) or stand.get("kriterium") != pruefung.vertrag(schritt):
        return nein("Das Prüfkriterium fehlt oder hat sich geändert.")
    if pruefung.fassung(schritt) != kennung.get("fassung"):
        return nein("Die Ausgabe ist nicht mehr die quittierte Fassung.")
    if freigegeben is not True:
        return nein("Die Freigabe fehlt; die Quittung ersetzt sie nicht.")
    schluessel = f"{kennung['schritt']}@{kennung['fassung']}"
    if _datei(ausgang, schluessel).exists():
        return nein("Diese Fassung ist schon ausgeführt.")
    try:
        res = zander.quittung_einloesen(run_id, quittung.get("id"), dict(kennung)) if zander else None
    except Exception as exc:  # noqa: BLE001 – Ausfall: keine Wirkung
        res, fehler = None, type(exc).__name__
    else:
        fehler = ""
    warum = _eingeloest(res, quittung, kennung, run_id)
    if warum:
        return nein(f"Zander hat die Quittung nicht eingelöst: {fehler or warum}")
    # Unmittelbar vor der Ablage noch einmal: dieselbe Fassung, ausdrückliche Freigabe, noch nicht ausgeführt
    if stand.get("kriterium") != pruefung.vertrag(schritt) or not pruefung.pflicht(schritt):
        return nein("Der Schrittvertrag hat sich während des Einlösens geändert.")
    if pruefung.fassung(schritt) != kennung["fassung"]:
        return nein("Die Ausgabe hat sich während des Einlösens geändert.")
    if freigegeben is not True:
        return nein("Die Freigabe fehlt; die Quittung ersetzt sie nicht.")
    if not wirkung(ausgang, schluessel, schritt):
        return nein("Diese Fassung ist schon ausgeführt.")
    stand["quittung"] = res["quittung"]
    pruefung.stand_schreiben(schritt, stand)
    return {"ausgefuehrt": True, "grund": "", "erneut": bool(res.get("erneut"))}
