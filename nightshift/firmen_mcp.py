"""Die Werkzeuge einer Firma als MCP-Server über stdio: damit jeder Ausführer (z. B. die Kimi Code CLI) dieselben
Werkzeuge mit denselben Leitplanken hat wie ein Lauf mit dem Agent SDK (Kassenbuch, E-Mail-Limits, Autonomie, X,
GitHub). Code-Werkzeuge (Push mit Token) gibt es nur, wenn der GitHub-Token in der Umgebung steht; Kimi-Läufe
bekommen ihn nicht.

Aufruf (durch die CLI): python -m nightshift.firmen_mcp --ordner <Firmenordner>
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path


async def bedienen(ordner: Path) -> None:
    from mcp.server.stdio import stdio_server

    async with stdio_server() as (lesen, schreiben):
        sys.stdout = sys.stderr          # stdout gehört dem Protokoll: nichts anderes darf dorthin
        server = bauen(ordner)
        await server.run(lesen, schreiben, server.create_initialization_options())


def bauen(ordner: Path):
    from .config import load_company, load_settings
    from .ledger import Ledger
    from .tools import build_company_mcp_server
    from .zander_client import ZanderClient

    settings = load_settings()
    company = load_company(ordner)
    zander = ZanderClient.from_env(company.slug)
    role = zander.rolle() if zander else None
    if zander:                           # Autonomie wie im Lauf: was in Zander gesetzt ist, gilt
        soll = zander.heartbeat("laeuft").get("autonomy")
        if soll in ("draft", "full"):
            company.autonomy = soll
    return build_company_mcp_server(settings, company, Ledger(company), role=role, zander=zander)["instance"]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="firmen_mcp")
    ap.add_argument("--ordner", required=True)
    asyncio.run(bedienen(Path(ap.parse_args(argv).ordner).resolve()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
