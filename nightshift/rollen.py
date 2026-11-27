"""Nightshift als Arbeitsmodus einer Rolle aus Zanders Organigramm.

Die Rolle in Zander ist die Quelle: Anweisung (Auftrag, Arbeitsweise, Gelerntes, mit Erbfolge), Unteragenten
(Kindrollen), Nachtzeit, Modell, Höchstzahl an Schritten. Nightshift führt aus und meldet zurück: Schritte des
Laufs, Gelerntes aus der Reflexion, einen Spiegel des Stands (STATE, Lehren, Kennzahlen) für Gespräche mit der
Rolle. Ist Zander nicht erreichbar, gilt alles Lokale (company.yaml, OVERRIDES.md, prompts/agents) wie bisher.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

MAX_DETAIL = 1500
BATCH = 5            # Schritte gehen fast live an Zander
_SECRET = re.compile(r"(?i)(sk-[a-z0-9_-]{8,}|ghp_[a-z0-9]{8,}|bearer\s+[a-z0-9._-]{12,}|token[=:]\s*\S{8,})")


def role_block(role: dict | None) -> str:
    """Abschnitt für den Systemprompt: die Anweisung der Rolle aus Zander (von Alex, gilt vor lokalen Overrides),
    dazu die Ziele aus Zander mit Fortschritt."""
    if not role or not str(role.get("anweisung") or "").strip():
        return ""
    who = ", ".join(z.get("titel", "") for z in role.get("zustaendig") or [] if z.get("titel"))
    goals = [g for g in role.get("ziele") or [] if isinstance(g, dict) and g.get("titel")]
    goal_text = ""
    if goals:
        lines = []
        for g in goals:
            progress = f" — {g['fortschritt']} %" if g.get("fortschritt") is not None else ""
            metric = (f" (KPI `{g['messgroesse']}`: {g.get('aktuell') if g.get('aktuell') is not None else '–'} of "
                      f"{g.get('zielwert') or '?'})") if g.get("messgroesse") else ""
            lines.append(f"- {g['titel']}{metric}{progress}")
        goal_text = ("\n### Goals set in Zander (log the KPIs named here with log_kpi and in kennzahlen)\n"
                     + "\n".join(lines) + "\n")
    return ("\n## Your role in the owner's organisation (from Zander — follow this; it overrides local overrides)\n\n"
            + (f"Responsible for: {who}\n\n" if who else "")
            + str(role["anweisung"]).strip() + "\n" + goal_text)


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
    """Sammelt Schritte aus den Nachrichten des Agent SDK und schickt sie gebündelt an Zander."""

    def __init__(self, zander, run_id: int | None) -> None:
        self.zander = zander
        self.run_id = run_id
        self.pending: list[dict] = []
        self.count = 0

    def __call__(self, message) -> None:
        kind = type(message).__name__
        if kind != "AssistantMessage":
            return
        for block in getattr(message, "content", []) or []:
            text = getattr(block, "text", None)
            name = getattr(block, "name", None)
            if text:
                self._add({"art": "denken", "titel": _clean(text.strip().split("\n", 1)[0], 200),
                           "detail": _clean(text)})
            elif name:
                args = getattr(block, "input", None) or {}
                if name in ("Task", "Agent"):
                    sub = str(args.get("subagent_type") or args.get("agent") or "")
                    self._add({"art": "unteragent", "rolle": sub, "titel": _clean(args.get("description") or sub, 200),
                               "detail": _clean(args.get("prompt") or "")})
                else:
                    target = args.get("file_path") or args.get("path") or args.get("command") or args.get("url") or ""
                    self._add({"art": "werkzeug", "titel": _clean(f"{name} {target}".strip(), 200),
                               "detail": _clean(str(args)[:600])})

    def _add(self, step: dict) -> None:
        self.pending.append(step)
        self.count += 1
        if len(self.pending) >= BATCH:
            self.flush()

    def flush(self) -> None:
        if self.zander and self.pending:
            self.zander.schritte(self.run_id, self.pending)
        self.pending = []

    def result(self, text: str, *, error: bool = False) -> None:
        self._add({"art": "fehler" if error else "ergebnis", "titel": _clean(text.strip().split("\n", 1)[0], 200),
                   "detail": _clean(text, 3000)})
        self.flush()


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
