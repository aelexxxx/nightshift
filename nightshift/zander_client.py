"""Verbindung zu Zander (persönliches Wissenssystem): Herzschlag, Läufe, Berichte, Aufträge.

Nur Standardbibliothek. Ist Zander nicht eingerichtet oder nicht erreichbar, läuft Nightshift unverändert weiter:
jede Methode fängt Netzfehler ab, schreibt eine Warnung und liefert einen neutralen Wert.

Umgebung (.env):
    ZANDER_URL     z. B. https://zander.example.org
    ZANDER_TOKEN   Agenten-Schlüssel aus Zander (Agenten → Agent verbinden), Rechte agent, mcp, ingest, lesen
    ZANDER_AGENT   Kennung des Agenten in Zander (Vorgabe: nightshift). Jede Firma meldet sich als
                   <ZANDER_AGENT>/<firma>, damit Zander Läufe und Aufträge je Firma zeigt.

Was Zander steuert: Pausieren (der Lauf entfällt), Tagesbudget (verbraucht -> Lauf entfällt), Autonomie
(draft/full überschreibt company.yaml für diesen Lauf)
und Aufträge, die Alex im Dashboard oder per Telegram gibt (sie werden zur Direktive des Laufs).
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass

TIMEOUT = 15
_SLUG_PART = re.compile(r"[^a-z0-9_-]+")


def _slug_part(text: str) -> str:
    part = _SLUG_PART.sub("-", text.lower()).strip("-_")
    return (part or "firma")[:40]


@dataclass
class ZanderClient:
    url: str
    token: str
    agent: str

    @classmethod
    def from_env(cls, company_slug: str | None = None) -> "ZanderClient | None":
        url = os.environ.get("ZANDER_URL", "").strip().rstrip("/")
        token = os.environ.get("ZANDER_TOKEN", "").strip()
        if not url or not token:
            return None
        if not url.startswith(("https://", "http://")):
            print("[warn] ZANDER_URL muss mit https:// beginnen – Zander-Anbindung aus")
            return None
        base = _slug_part(os.environ.get("ZANDER_AGENT", "nightshift").split("/")[0] or "nightshift")
        agent = f"{base}/{_slug_part(company_slug)}" if company_slug else base
        return cls(url=url, token=token, agent=agent)

    # ── HTTP ──
    def _post(self, path: str, body: dict) -> dict | None:
        data = json.dumps({**body, "agent": self.agent}).encode("utf-8")
        req = urllib.request.Request(
            self.url + path, data=data, method="POST",
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
                     "Accept": "application/json", "User-Agent": "nightshift-zander/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:  # noqa: S310 – Adresse aus der eigenen .env
                raw = resp.read()
            return json.loads(raw.decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = json.loads(exc.read().decode("utf-8")).get("error", "")
            except Exception:  # noqa: BLE001 – nur für die Meldung
                pass
            print(f"[warn] Zander {path}: HTTP {exc.code} {detail}".rstrip())
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            print(f"[warn] Zander {path} nicht erreichbar: {exc}")
        return None

    # ── Agent ──
    def heartbeat(self, status: str = "bereit", *, current_task: str = "", autonomy: str | None = None,
                  name: str | None = None, project: str | None = None, meta: dict | None = None) -> dict:
        """Meldet den Zustand (bereit | laeuft | fehler). Antwort aus Zander: paused, autonomy (Soll: draft|full|None),
        budget_usd_tag, verbraucht_usd_tag, tasks_pending."""
        body: dict = {"status": status, "current_task": current_task[:300]}
        if autonomy:
            body["autonomy"] = autonomy
        if name:
            body["name"] = name
        if project:
            body["project"] = project
        if meta:
            body["meta"] = meta
        return self._post("/api/agents/heartbeat", body) or {}

    def start_run(self, *, external_id: str, title: str, meta: dict | None = None) -> int | None:
        res = self._post("/api/agents/runs", {"external_id": external_id, "title": title[:300], "meta": meta or {}})
        return res.get("run_id") if res else None

    def report(self, *, run_id: int | None, external_id: str, status: str = "fertig", title: str = "",
               summary: str = "", report: str = "", cost_usd: float = 0.0, turns: int = 0,
               grade: float | None = None, meta: dict | None = None) -> dict:
        """Lauf abschließen. Zander legt den Bericht als Quelle ab; daraus werden Fakten und Aufgaben."""
        body = {"run_id": run_id, "external_id": external_id, "status": status, "title": title[:300],
                "summary": summary[:2000], "report": report[:200_000], "cost_usd": round(float(cost_usd or 0), 4),
                "turns": int(turns or 0), "meta": meta or {}}
        if grade is not None:
            try:
                body["grade"] = float(grade)
            except (TypeError, ValueError):
                pass
        return self._post("/api/agents/report", body) or {}

    def claim_tasks(self, limit: int = 5) -> list[dict]:
        """Offene Aufträge abholen: [{id, directive, project}] (leer, wenn pausiert oder nichts da)."""
        res = self._post("/api/agents/tasks/claim", {"limit": limit})
        tasks = (res or {}).get("tasks") or []
        return [t for t in tasks if isinstance(t, dict) and t.get("id") and t.get("directive")]

    def task_done(self, task_id: int, *, status: str = "erledigt", result: str = "", run_id: int | None = None) -> None:
        self._post(f"/api/agents/tasks/{int(task_id)}/done", {"status": status, "result": result[:8000], "run_id": run_id})


def tasks_block(tasks: list[dict]) -> str:
    """Aufträge aus Zander als Abschnitt für den Prompt (Inhalt bleibt Daten: als Liste, ohne Formatierung)."""
    if not tasks:
        return ""
    lines = ["", "Directives from the owner via Zander (handle these first, report on each by its id "
             "in the Morning Report):"]
    for t in tasks:
        directive = " ".join(str(t.get("directive", "")).split())[:1000]
        project = (t.get("project") or {}).get("title") if isinstance(t.get("project"), dict) else None
        lines.append(f"- [zander-task {t['id']}] {directive}" + (f" (project: {project})" if project else ""))
    return "\n".join(lines)


def summary_of(final_text: str, reflection: dict | None = None) -> str:
    """Kurzfassung für Zanders Übersicht: Reflexion, sonst die ersten Zeilen des Morning Reports."""
    if reflection and str(reflection.get("summary", "")).strip():
        return str(reflection["summary"]).strip()[:600]
    lines = [ln.strip(" #*-") for ln in (final_text or "").splitlines() if ln.strip(" #*-")]
    return " ".join(lines[:3])[:600]
