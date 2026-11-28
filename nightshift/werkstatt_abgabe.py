"""`werkstatt-abgabe`: ein Projektordner als Programm an Zanders Werkstatt (docs/WERKSTATT.md in Zander).

Für Projekte, die zu groß für einen Werkzeugaufruf sind. Packt den Ordner als tar.gz (ohne node_modules, .git, dist,
build, .env*, __pycache__, .venv) und schickt ihn an `POST /api/agents/werkstatt/programm`. Zugang aus der Umgebung,
die Nightshift dem Lauf mitgibt: ZANDER_URL, ZANDER_MCP_TOKEN (sonst ZANDER_TOKEN), ZANDER_MCP_AGENT.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import sys
import tarfile
from pathlib import Path

import requests

AUSLASSEN = {"node_modules", ".git", "dist", "build", "__pycache__", ".venv", "venv", ".next", ".cache", ".kimi-code",
             ".turbo", "coverage"}
MAX_BYTES = 50 * 1024 * 1024


def packen(ordner: Path) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path in sorted(ordner.rglob("*")):
            rel = path.relative_to(ordner)
            if any(part in AUSLASSEN for part in rel.parts) or rel.name.startswith(".env") or path.is_symlink():
                continue
            if path.is_file():
                tar.add(path, arcname=str(rel), recursive=False)
    data = buf.getvalue()
    if len(data) > MAX_BYTES:
        raise SystemExit(f"Archiv zu groß ({len(data) // 1024 // 1024} MB)")
    return data


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="werkstatt-abgabe", description=__doc__.split("\n")[0])
    p.add_argument("--erzeugnis", type=int, required=True, help="erzeugnis_id aus [werkstatt <id>]")
    p.add_argument("--ordner", required=True)
    p.add_argument("--laufzeit", choices=["node", "python"], required=True)
    p.add_argument("--start", required=True, help="Startbefehl, lauscht auf 0.0.0.0:$PORT")
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--bauen", default="", help="Bauschritt, z. B. npm run build")
    p.add_argument("--datenbank", action="store_true", help="eigene Postgres (DATABASE_URL)")
    p.add_argument("--geheimnis", action="append", default=[], help="Name einer Umgebungsvariable, die Zander erzeugt")
    p.add_argument("--titel", default="")
    p.add_argument("--zusammenfassung", default="")
    a = p.parse_args(argv)
    url = os.environ.get("ZANDER_URL", "").rstrip("/")
    token = os.environ.get("ZANDER_MCP_TOKEN") or os.environ.get("ZANDER_TOKEN", "")
    agent = os.environ.get("ZANDER_MCP_AGENT", "")
    if not url or not token:
        print("ZANDER_URL oder Schlüssel fehlt", file=sys.stderr)
        return 1
    ordner = Path(a.ordner).resolve()
    if not ordner.is_dir():
        print(f"Ordner fehlt: {ordner}", file=sys.stderr)
        return 1
    archiv = packen(ordner)
    body = {"erzeugnis_id": a.erzeugnis, "laufzeit": a.laufzeit, "start": a.start, "port": a.port, "bauen": a.bauen,
            "datenbank": a.datenbank, "geheimnisse": a.geheimnis, "titel": a.titel,
            "zusammenfassung": a.zusammenfassung, "archiv_b64": base64.b64encode(archiv).decode()}
    if agent:
        body["agent"] = agent
    headers = {"Authorization": f"Bearer {token}"}
    if agent:
        headers["X-Zander-Agent"] = agent
    try:
        r = requests.post(f"{url}/api/agents/werkstatt/programm", json=body, headers=headers, timeout=300)
    except requests.RequestException as exc:
        print(f"Zander nicht erreichbar: {type(exc).__name__}", file=sys.stderr)
        return 1
    try:
        out = r.json()
    except ValueError:
        out = {"text": r.text[:500]}
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0 if r.status_code < 300 else 1


if __name__ == "__main__":
    raise SystemExit(main())
