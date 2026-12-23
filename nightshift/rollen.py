"""Nightshift als Arbeitsmodus einer Rolle aus Zanders Organigramm.

Die Rolle in Zander ist die Quelle: Anweisung (Auftrag, Arbeitsweise, Gelerntes, mit Erbfolge), Unteragenten
(Kindrollen), Nachtzeit, Modell, Höchstzahl an Schritten. Nightshift führt aus und meldet zurück: Schritte des
Laufs, Gelerntes aus der Reflexion, einen Spiegel des Stands (STATE, Lehren, Kennzahlen) für Gespräche mit der
Rolle. Ist Zander nicht erreichbar, gilt alles Lokale (company.yaml, OVERRIDES.md, prompts/agents) wie bisher.
"""

from __future__ import annotations

import re
import shutil
import time
from pathlib import Path

MAX_DETAIL = 1500
MAX_AUSGABE = 4000     # wie in Zander (agents_ext.MAX_AUSGABE)
BATCH = 5            # Schritte gehen fast live an Zander
WARTUNGS_MAX_TURNS = 25
_SECRET = re.compile(r"(?i)(sk-[a-z0-9_-]{8,}|ghp_[a-z0-9]{8,}|bearer\s+[a-z0-9._-]{12,}|token[=:]\s*\S{8,})")


def offene_fragen_block(role: dict | None, *, hat_arbeit: bool = False) -> tuple[str, bool]:
    """Offene unbeantwortete Fragen an Alex als Prompt-Block + Flag, ob der Lauf gedrosselt werden soll."""
    items = [f for f in (role or {}).get("offene_fragen") or [] if isinstance(f, dict) and str(f.get("text") or "").strip()]
    if not items:
        return "", False
    lines = []
    wartet_lang = False
    for f in items[:15]:
        gefragt = int(f.get("gefragt") or 1)
        tage = float(f.get("seit_tagen") or 0)
        if gefragt >= 2 or tage >= 3:
            wartet_lang = True
        meta = []
        if gefragt > 1:
            meta.append(f"asked ×{gefragt}")
        if tage >= 1:
            meta.append(f"open {int(tage)}d")
        suffix = f" ({', '.join(meta)})" if meta else ""
        lines.append(f"- #{f.get('id', '?')}: {_clean(str(f['text']).strip(), 200)}{suffix}")
    drosseln = wartet_lang and not hat_arbeit
    hinweis = ("\nDo NOT re-ask these questions or open duplicate blocker questions in Zander. "
               "If work depends on them, skip that work."
               + (f" Because owner answers are still pending and no new task arrived, this run is capped at "
                  f"{WARTUNGS_MAX_TURNS} turns: only do clearly unblocked work, otherwise write a brief status "
                  f"update and finish early." if drosseln else ""))
    return ("\n\n## Open questions already waiting for the owner (DO NOT ask again)\n\n"
            + "\n".join(lines) + "\n" + hinweis), drosseln


def role_block(role: dict | None) -> str:
    """Anweisung der Rolle aus Zander (von Alex, gilt vor lokalen Overrides)."""
    if not role or not str(role.get("anweisung") or "").strip():
        return ""
    who = ", ".join(z.get("titel", "") for z in role.get("zustaendig") or [] if z.get("titel"))
    return ("\n## Your role in the owner's organisation (from Zander — follow this; it overrides local overrides)\n\n"
            + (f"Responsible for: {who}\n\n" if who else "")
            + str(role["anweisung"]).strip() + "\n")


def role_goals(role: dict) -> str:
    """Bestätigte Ziele samt Zeitraum und aktuellem Fortschritt."""
    lines = []
    for g in role.get("ziele") or []:
        if not isinstance(g, dict) or not g.get("titel"):
            continue
        progress = f" — {g['fortschritt']} %" if g.get("fortschritt") is not None else ""
        metric = (f" (KPI `{g['messgroesse']}`: {g.get('aktuell') if g.get('aktuell') is not None else '–'} of "
                  f"{g.get('zielwert') or '?'})") if g.get("messgroesse") else ""
        period = f" · {g['zeitraum']}" if g.get("zeitraum") else ""
        if g.get("frist_abgelaufen"):
            period += " (deadline passed, do not assume a new date)"
        lines.append(f"- {g['titel']}{metric}{progress}{period}")
    if not lines:
        return ""
    return ("\n### Goals set in Zander (log the KPIs named here with log_kpi and in kennzahlen)\n"
            + "\n".join(lines) + "\n")


def merge_subagents(base: dict, role: dict | None, factory) -> dict:
    """Unteragenten aus den Kindrollen der Rolle über die mitgelieferten legen (gleicher Name: die Rolle gewinnt).
    `factory(description, prompt, model)` baut die SDK-Definition."""
    out = dict(base)
    for sub in (role or {}).get("unteragenten") or []:
        name = str(sub.get("name") or "").strip()
        prompt = str(sub.get("anweisung") or "").strip()
        if not name or not prompt:
            continue
        out[name] = factory(str(sub.get("beschreibung") or sub.get("titel") or "Specialist agent."), prompt,
                            sub.get("modell") or None)
    return out


def _clean(text: str, limit: int = MAX_DETAIL) -> str:
    text = _SECRET.sub("[…]", str(text or ""))
    return text if len(text) <= limit else text[: limit - 1] + "…"


class StepRecorder:
    """Sammelt Schritte aus den Nachrichten des Agent SDK und schickt sie gebündelt an Zander.

    Jeder Werkzeug- und Unteragenten-Schritt trägt seine `tool_use_id`, Schritte innerhalb eines Unteragenten dazu
    `parent_tool_use_id` (Zander macht daraus `eltern_nr`). Kommt das Ergebnis (`ToolResultBlock` in einer
    `UserMessage`), folgt ein Nachtrag mit derselben `tool_use_id`: `ausgabe` (gekürzt, ohne Geheimnisse), `dauer_ms`,
    `fehler`. Unbekanntes wird übergangen, nie ein Fehler."""

    def __init__(self, zander, run_id: int | None, *, clock=time.monotonic) -> None:
        self.zander = zander
        self.run_id = run_id
        self.pending: list[dict] = []
        self.count = 0
        self.clock = clock
        self.offen: dict[str, float] = {}     # tool_use_id -> Startzeit, bis das Ergebnis kommt

    def __call__(self, message) -> None:
        kind = type(message).__name__
        parent = str(getattr(message, "parent_tool_use_id", None) or "")
        content = getattr(message, "content", None)
        if kind not in ("AssistantMessage", "UserMessage") or not isinstance(content, list):
            return
        for block in content:
            if kind == "UserMessage":
                tool_use_id = getattr(block, "tool_use_id", None)
                if tool_use_id:
                    self.ausgabe(str(tool_use_id), getattr(block, "content", None),
                                 fehler=bool(getattr(block, "is_error", False)))
                continue
            text = getattr(block, "text", None)
            name = getattr(block, "name", None)
            if text:
                self.denken(text, parent=parent)
            elif name:
                self.werkzeug(str(name), getattr(block, "input", None) or {},
                              tool_use_id=str(getattr(block, "id", None) or ""), parent=parent)

    def denken(self, text: str, *, parent: str = "") -> None:
        step = {"art": "denken", "titel": _clean(text.strip().split("\n", 1)[0], 200), "detail": _clean(text)}
        if parent:
            step["parent_tool_use_id"] = parent
        self._add(step)

    def werkzeug(self, name: str, args: dict, *, tool_use_id: str = "", parent: str = "") -> None:
        args = args if isinstance(args, dict) else {}
        if name in ("Task", "Agent"):
            sub = str(args.get("subagent_type") or args.get("agent") or "")
            step = {"art": "unteragent", "rolle": sub, "titel": _clean(args.get("description") or sub, 200),
                    "detail": _clean(args.get("prompt") or "")}
        else:
            target = args.get("file_path") or args.get("path") or args.get("command") or args.get("url") or ""
            step = {"art": "werkzeug", "titel": _clean(f"{name} {target}".strip(), 200),
                    "detail": _clean(str(args)[:600])}
        if tool_use_id:
            step["tool_use_id"] = tool_use_id
            self.offen[tool_use_id] = self.clock()
        if parent:
            step["parent_tool_use_id"] = parent
        self._add(step)

    def ausgabe(self, tool_use_id: str, inhalt, *, fehler: bool = False) -> None:
        """Nachtrag zum Schritt mit dieser `tool_use_id`; Ergebnisse zu unbekannten Aufrufen werden übergangen."""
        start = self.offen.pop(tool_use_id, None)
        if start is None:
            return
        self._add({"tool_use_id": tool_use_id, "ausgabe": _clean(_als_text(inhalt), MAX_AUSGABE),
                   "dauer_ms": max(0, int(round((self.clock() - start) * 1000))), "fehler": bool(fehler)})

    def _add(self, step: dict) -> None:
        self.pending.append(step)
        self.count += 1
        if len(self.pending) >= BATCH:
            self.flush()

    def flush(self) -> None:
        if self.zander and self.pending:
            self.zander.schritte(self.run_id, self.pending)
        self.pending = []

    def pruefung(self, titel: str, detail: str, zeile: str, schluessel: str) -> bool:
        """Ergebnis einer Schrittprüfung (`pruefung.Schrittpruefung`) als eigener Schritt mit `pruefung`; derselbe
        `schluessel` als `tool_use_id` trägt ein späteres Ergebnis am selben Schritt nach.
        -> von Zander angenommen?"""
        self.flush()
        if not self.zander:
            return False
        self.count += 1
        return bool(self.zander.schritte(self.run_id, [{"art": "ergebnis", "titel": _clean(titel, 200),
                                                        "detail": _clean(detail), "tool_use_id": schluessel,
                                                        "pruefung": zeile}]))

    def quittung(self, titel: str, detail: str, zeile: str, schluessel: str, kennung: dict) -> dict | None:
        """Pflichtprüfung (`pruefung.Schrittpruefung`, Zander FUND4): wie `pruefung`, dazu `quittung` mit Schritt,
        Versuch und Fassung. -> Zanders Quittung oder None."""
        self.flush()
        if not self.zander:
            return None
        self.count += 1
        return self.zander.quittung(self.run_id, {"art": "ergebnis", "titel": _clean(titel, 200),
                                                  "detail": _clean(detail), "tool_use_id": schluessel,
                                                  "pruefung": zeile, "quittung": dict(kennung)})

    def result(self, text: str, *, error: bool = False) -> None:
        self._add({"art": "fehler" if error else "ergebnis", "titel": _clean(text.strip().split("\n", 1)[0], 200),
                   "detail": _clean(text, 3000)})
        self.flush()


def _als_text(inhalt) -> str:
    """Inhalt eines Werkzeug-Ergebnisses als Text: Zeichenkette oder Liste von Blöcken ({type: text, text})."""
    if inhalt is None:
        return ""
    if isinstance(inhalt, str):
        return inhalt
    if isinstance(inhalt, list):
        teile = []
        for item in inhalt:
            if isinstance(item, dict):
                teile.append(str(item.get("text") or (f"[{item.get('type')}]" if item.get("type") else "")))
            else:
                teile.append(str(getattr(item, "text", None) or item))
        return "\n".join(t for t in teile if t)
    return str(inhalt)


MAX_UPLOAD = 4 * 1024 * 1024
MAX_UPLOADS = 15


def collect_artifacts(company, artefakte: list | None) -> list[dict]:
    """Die im Bericht genannten Dateien (struktur["artefakte"]) zum Hochladen: nur innerhalb des Firmenordners,
    keine versteckten Dateien, höchstens 4 MB und 15 Stück."""
    import base64
    import mimetypes

    root = company.path.resolve()
    out: list[dict] = []
    for item in artefakte or []:
        if not isinstance(item, dict) or len(out) >= MAX_UPLOADS:
            continue
        rel = str(item.get("pfad") or "").strip().lstrip("/")
        if not rel or any(part.startswith(".") for part in Path(rel).parts):
            continue
        path = (root / rel).resolve()
        if root not in path.parents or not path.is_file() or path.stat().st_size > MAX_UPLOAD:
            continue
        mime = mimetypes.guess_type(path.name)[0] or ("text/markdown" if path.suffix == ".md" else "")
        out.append({"pfad": str(path.relative_to(root)), "titel": str(item.get("titel") or "")[:200],
                    "zusammenfassung": str(item.get("zusammenfassung") or "")[:1000], "mime": mime,
                    "inhalt_b64": base64.b64encode(path.read_bytes()).decode("ascii")})
    return out


MAX_SPIEGEL_DATEIEN = 10
MAX_SPIEGEL_GROESSE = 1024 * 1024


def changed_workspace(company, since: float) -> list[dict]:
    """Dateien in workspace/, die sich seit `since` (Zeitstempel) geändert haben: für den Spiegel in Zander, damit ein
    Nachfolger dieselben Dateien sieht (höchstens 10, je 1 MB, keine versteckten)."""
    root = company.workspace
    if not root.exists():
        return []
    items = []
    for path in sorted(root.rglob("*"), key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True):
        if len(items) >= MAX_SPIEGEL_DATEIEN:
            break
        rel = path.relative_to(company.path)
        if (path.is_file() and not path.is_symlink() and path.stat().st_mtime >= since
                and path.stat().st_size <= MAX_SPIEGEL_GROESSE and not any(p.startswith(".") for p in rel.parts)):
            items.append({"pfad": str(rel), "titel": path.name})
    return items


def goals_payload(goals: dict) -> dict:
    """goals.yaml (north_star, goals: [{name|goal, metric, target, by}]) für Zander."""
    items = []
    for g in (goals or {}).get("goals") or []:
        if not isinstance(g, dict):
            continue
        title = str(g.get("name") or g.get("goal") or g.get("title") or g.get("metric") or "").strip()
        if title:
            items.append({"titel": title[:160], "messgroesse": str(g.get("metric") or "")[:80],
                          "zielwert": str(g.get("target") or "")[:40], "bis": str(g.get("by") or "")[:40]})
    return {"nordstern": str((goals or {}).get("north_star") or "").strip()[:300], "ziele": items}


def _tail(path: Path, limit: int) -> str:
    if not path.exists():
        return ""
    text = path.read_text(encoding="utf-8", errors="replace")
    return text[-limit:]


def mirror(zander, company) -> None:
    """Stand der Firma an die Rolle spiegeln: Grundlage, wenn Alex im Chat mit ihr spricht."""
    if not zander:
        return
    zander.spiegel({"stand": _tail(company.path / "STATE.md", 3500),
                    "lehren": _tail(company.memory / "LESSONS.md", 2000),
                    "kennzahlen": _tail(company.path / "kpis.csv", 1200),
                    "ziele": _tail(company.path / "goals.yaml", 1200)})


_SAFE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")


def ensure_companies(roles: list[dict], companies_dir: Path, template_dir: Path) -> list[str]:
    """Aktive Agentenrollen ohne Ordner: aus der Vorlage anlegen (company.yaml aus der Rolle). -> neue Firmen."""
    created = []
    for role in roles:
        firma = str(role.get("firma") or "")
        if not role.get("aktiv") or not _SAFE.match(firma):
            continue
        dest = companies_dir / firma
        if dest.exists():
            continue
        shutil.copytree(template_dir, dest)
        yaml_file = dest / "company.yaml"
        text = yaml_file.read_text(encoding="utf-8")
        title = str(role.get("titel") or firma).replace("\n", " ").replace(":", " –")[:80]
        text = text.replace("name: My Company", f"name: {title}")
        mission = " ".join(str(role.get("auftrag") or "").split())[:600]
        if mission:
            text = text.replace("mission: >\n  Describe the business", f"mission: >\n  {mission}")
        # aus Zander angelegt: ein eigenes Projekt von Alex, kein Geschäft (kein Vertrieb, keine Ansprache)
        text = text.replace("\nmode: firma", "\nmode: interesse") if "\nmode:" in text else text + "\nmode: interesse\n"
        yaml_file.write_text(text, encoding="utf-8")
        idea = dest / "IDEA.md"
        idea.write_text(f"# {title}\n\n{mission or 'Auftrag siehe Rolle in Zander.'}\n\n"
                        f"Zuständig für: {', '.join(role.get('zustaendig') or []) or '–'}\n", encoding="utf-8")
        created.append(firma)
    return created


def night_time(roles: list[dict], firma: str) -> str | None:
    """Nachtzeit (HH:MM) der Rolle dieser Firma aus Zander, sonst None."""
    for role in roles:
        if role.get("firma") == firma and re.match(r"^\d{1,2}:\d{2}$", str(role.get("nacht_um") or "")):
            return str(role["nacht_um"])
    return None
